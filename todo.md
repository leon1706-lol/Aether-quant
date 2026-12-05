# To-Do — Objectives Canvas

The owner's live brief for what to do next; rewritten as objectives change (history lives in
`development/Changelog.md` and `development/Problems.md`).

-----
# Current objective: V6.7.3 — ready for the workstation (RTX 5080, 32 GB, Ryzen 9 9950X3D)

**State (2026-12-04): built and tested on the 4 GB PC, uncommitted (the owner commits, messages `V6.7.3.N`).** Plan: `C:\Users\Blackhead\.claude\plans\for-the-next-phase-velvety-scott-of-41b675de-c298-4d51-848a-63149db0df73.md`. Entries #444-#450 in `development/Problems.md`; the Changelog's "Phase V6.7.3".
- **Done:** the opt-in compute options on every trainer, the lab, sweeps and `aq cycle retrain` (`retraining/compute.py`), the `high` memory profile, the dataset cache, parallel windows, points and ablations, the trial-ledger lock, `aq test --workers`, `aq hardware show|verify|profile`, `aq bench train`, `aq migrate export|import|verify`, `scripts/new_pc_setup.ps1`, `requirements/lock/gpu.txt` (torch 2.15.0+cu132, Python 3.14) and the `python-newest` CI job, the rules and docs keyed on the machine class.
- **Not done, needs the GPU:** the real CUDA proof. Everything GPU-side is tested with fakes and a CPU alias device; `aq hardware verify` on the new machine is the proof, and it closes #444, #445 and #446. Python 3.15 waits for `aether-vault` cp315 wheels (`ml/evaluation/v673/python_support.json`).

## When the new PC arrives (the order is in `docs/getting-started/new-machine.md`)
1. **Old PC:** commit, then `aq migrate export --dest <drive> --include-secrets` (the drive then holds secrets; wipe the folder after the import).
2. **New PC:** NVIDIA driver (R595 or newer); `powershell -File scripts/new_pc_setup.ps1`, then `-InstallTools` (accept each license yourself; start Docker Desktop once); `[wsl2] memory=16GB` in `%USERPROFILE%\.wslconfig`.
3. `scripts/new_pc_setup.ps1 -Project -RepoPath <path>` (or `-FromBundle <drive>\aq-transfer\repo.bundle`), then `aq migrate import --source <drive>\aq-transfer --repo <path> --yes` and `aq migrate verify --manifest <drive>\aq-transfer\manifest.json`.
4. `aq doctor` (all ok), `aq hardware show`, **`aq hardware verify`**, `aq bench train --matrix --save`; optionally `aq hardware profile --set workstation`.
5. `aq test --workers N` (N from `aq doctor`), `aq test --coverage --workers N`, `scripts/clean_checkout_test.ps1`.
6. `aq backtest --dry-run`, then one real `aq backtest --no-publish`: does local Docker reproduce the pin (2026-11-28_21-15-09, Sharpe 0.653)?
7. A real GPU run: `aq cycle retrain --host local --procedure stack --estimate --memory-profile high`, then a one-window walk-forward with `--device cuda --precision bf16 --memory-profile high`; its IC against the CPU g0008 numbers in the Changelog (equal at float precision; a large gap is a bug).
8. Claude Code on the new machine: open the repo at its new path and check that the memory loaded (`MEMORY.md`). Then update this file: arrival done, the timings from `aq bench train`, the install size for the README, and the status of #444-#446.

-----
# Previous objective: V6.7.2 follow-up (waiting for the owner's commit)

**2026-11-29: verified, waiting for the owner's commit V6.7.2.2.** Re-verification of the override: full coverage at 100% (58,281 statements), mkdocs strict, the clean checkout 7,878 passed (run with `HYPOTHESIS_PROFILE=light`: twice in a row a too_slow stall hit it on this PC, #420). CI of V6.7.2.1 (a7289b5, pushed) was red; fixed here (#440 the axiom check, #441 `aq queue add` on Python 3.11, #442 `aq ci logs`), and the real axiom check passes on this PC (337 theorems, 0 problems). `aq check` had run nothing from PowerShell (#443); fixed, it now passes every gate (1,075 tests, changed modules at 100%).

V6.7.2 is complete and waits for the owner's commit. The open questions are under "Owner steps still open".

-----
# Previous objective: V6.7.2 — the model stack, diagnosed, repaired, rebuilt and retrained

**State (2026-11-28): COMPLETE, uncommitted (the owner commits, messages `V6.7.2.N`).** Plan: `C:\Users\Blackhead\.claude\plans\now-for-the-next-snazzy-trinket-of-8bed2185-84af-4c9b-a61c-1140fa81d313.md`. Entries #423-#443 in `development/Problems.md`; the Changelog's "Phase V6.7.2"; evidence in `ml/evaluation/v672/` (gitignored), vault records from `v672-rules` to `v672-moe1-final` (0a14c0be).
- **R-DIAG1 (#428):** the regime experts and the gate reach no traded position (the shipped config trades a weights file); every model early-stopped on 19 dates with a train-validation gap of 0.33-0.39.
- **Fixes (#423-#427, #433, #434):** daily early stopping on the traded heads, SWA around the best epoch, the walk-forward artifact check (`aq cycle retrain --verify`), `--config-overlay`, the lab's production pass-through; RAdam, Lookahead, SAM, residual trunks and mixture-of-experts rank heads, all default off; `aq stack diagnose`; `aq queue` (#429).
- **R-STACK1 (#430):** 0 of 23 survive (PBO 0.75); confirm found no winner. R-EX1 (#431): the example sequence model adopts the fixed recipe (0.141 against 0.126), published by the next tag.
- **Owner override (#432):** S04 + M02 retrained as g0008 and installed, "not verified". BT-S1 `2026-11-26_13-33-01` Sharpe 0.563 (pin 0.571, inside the noise band), drawdown 8.8%; long run `2026-11-26_14-07-07` 0.602. The README pin is moved. Undo: `python scripts/v672_install.py restore`. Model age now counts from 2026-11-25 (the 180-day stop falls on 2027-05-24).
- **R-MOE1 (#438):** the legacy mixture of experts combined with `ml_a1` ranked worse in every class (p05 −0.025), so the rules changed nothing; the owner wired it in by override (2026-11-28) after a clean Lean run within the band: `2026-11-28_21-15-09` Sharpe 0.653 against 0.563, drawdown 8.8%; long window 0.614. `phase_v2.model_book.legacy_moe` is on, the README pin moved, undo with `python scripts/v672_research.py moe-restore`. #439: the alpha proof now deflates by N = 285.
- **Verified on the PC (2026-11-28, after R-MOE1):** full `aq test --coverage --light-hypothesis` at 100% (58,218 statements; its one failure, the README's library count, synced and rerun green), `mkdocs build --strict`, the API pin, the clean checkout (7,875 passed, 0 failed), ruff, `aq phase check` (open only: the commit). Vault `v672-moe1-final` 0a14c0be.

-----
# Previous objective: V6.7.1 — CI repair, Dependabot, the `aq` CLI to 10/10, the model lab

**State (2026-11-21): COMPLETE, pushed (e2ea0d8, 4c60664, 89bac54), CI green on both operating systems.** Plan: `C:\Users\Blackhead\.claude\plans\so-for-the-next-glittery-melody.md`. The agent commits and pushes, then watches CI until green (owner decision). Entries #413-#422 in `development/Problems.md`; the Changelog's "Phase V6.7.1".
- **Done:** main green (#413, #414), every Dependabot PR applied on main and closed with grouped updates (#415, #416), the CLI audit with every command at 10/10 (`development/cli_audit.md`, enforced by `tests/test_cli_help_surface.py`), the new developer, owner and maintainer commands, the model lab with its data, signal and research commands (#422), the docs (guide, notebook, example, `docs/reference/cli.md`).
- **Released 2026-11-22:** tag `v6.7.1` on ef29bab (PyPI 6.7.1, the engine and dashboard images on GHCR, the signed example models); the local engine and dashboard images were rebuilt and smoke-tested. #419 proved by a real `aq backtest --no-publish` on the PC (`backtests/2026-11-22_11-54-37`). Nothing from V6.7.1 is open.

-----
# Previous objective: V6.6.10 (complete, committed in 997c126)

-----
# Next: leads and suspected bugs from V6.6.10 (untested; each lead needs a pre-registered round)

Evidence lives in `ml/evaluation/v6610/` (gitignored): `alpha_behaviour.json`, `retrain_compare.json`, `book2/r_book2.json`, `bt_r1/blend_blend.json`, `bt_r1_report/backtest_audit.json`. Window for the Lean numbers: 2023-07-01 to 2026-11-02 (BT-R1 `2026-11-20_12-07-55`, pin `2026-11-16_16-25-28`).

**What we know about the 30% model book**
- It earns nothing on its own: Sharpe 0.04 alone (V6.6.9). In BT-R1, bonds lost $511 net over 139 trades, equities $576 over 138, and forex never traded. All the profit came from crypto (+$17.9k net) and the cash sweep (+$3.4k).
- It is decaying: the pin's first half (2023-07 to 2025-06) has Sharpe 1.17 with the risk-free rate, and the second half (2025-07 to 2026-11) has −0.17. Every R-BOOK2 trial also fails its second half (2021-04 to 2023-06).
- The rolling-IC floor is not the brake (#410). The shipped config trades a weights file, so `main.py` never reaches the member book or its gate. What limits it is the design below (leads M3 to M5).

**Model-performance leads (multi-asset book)**
- **M1. Trade the score that predicts.** b03 trades `ml_a1`, whose pooled 20-session rank IC on the selection window is 0.015 (t 0.62). `ml_a2`, the multitask sector-neutral head, has 0.078 (t 2.70), a half-life of 47 sessions, and 0.036 left after momentum, low volatility, carry and beta. R-BOOK2's nine `ml_a2` books still failed their second half. The next round should first explain that half (by class, year and regime with `evaluation/alpha_behaviour.py`) before designing books.
- **M2. One score source per class.** Each class is best predicted by a different score:
  - **Bonds:** `ml_a3` (IC 0.126).
  - **Crypto:** g0007's `ml_a1` (0.152, t 3.49, against 0.121 for the installed models).
  - **Equities:** near zero in every model (g0007 0.006, installed 0.019).
  - **Forex:** weak (0.029 / 0.054, t < 0.9).

  Candidates: a class-specific source, or a model book without equities. Check the crypto part's correlation with the 70% trend sleeve first.
- **M3. Fewer, larger positions.** The book spreads 30% across about 100 names (at most 0.5% per equity, 1.5% per bond). Equity fees come to about 30 bps per fill and bond fees to about 17 bps, because the $1 minimum fee hits tiny orders. Test top-k per class, or a higher `min_trade_usd`, offline with the Lean cost model.
- **M4. Forex never trades.** Forex weights change by at most 1.0% of equity (about $1,300) per rebalance, under `forex_min_trade_usd` 5,000. Either drop forex and give its weight to the other classes, or concentrate it into a few pairs. Check the broker's real forex minimum before lowering the setting.
- **M5. Cadence against half-life.** The book rebalances every 20 sessions, against `ml_a2`'s 47-session half-life. The 40-session trials (n02, n09) failed alone, so test cadence together with M3.
- **M6. Model age.** *Partly done in V6.7.2: g0008 (2026-11-25) is installed.* The models dated from 2026-10-12. g0007's scores stop at its score-end of 2023-06-30, and later rows are extrapolated with its scaler. Try a rolling retrain with a later score-end; the holdout ledger has to allow it first.
- **M7. The offline-to-Lean gap.** Offline the blend reaches Sharpe 0.617 (installed) / 0.612 (g0007); Lean gives 0.571 / 0.568, about 0.045 lower. Attribute it (`aq evaluate --attribute-lean`: fees, fill timing) before the next round, because a candidate's offline margin has to beat it.
- **M8. A noise band for installs.** *Done in V6.7.2 (R-INSTALL4).* g0007 missed R-INSTALL3 by 0.002 Sharpe, inside any bootstrap interval. A future install rule should pre-register a tolerance band, not a bare ≥.
- **Closed, do not repeat:**
  - Loss functions (R-LOSS1 0/5, #407).
  - The 70/30 flip until a book survives R-SLEEVE2 (#409).
  - Training, optimizer, depth and mixture-of-experts changes on protocol P2 (R-STACK1 0/23, #430).
  - The trial budget is N = 284, and R-BOOK2's PBO was 0.79 and R-STACK1's 0.75, so keep rounds small and well motivated.

**Safety decision (owner, rule 9)**
- **S1. No performance gate acts on the shipped book.** On the target-weights path only the trade locks act (15% drawdown, 5% daily) and the kill switch with its remaining triggers. The rolling-IC gate and the member-decision kill-switch reasons belong to the member book. Decide whether the model book needs its own rolling-IC or Sharpe gate on its own scores; this is the same question as the kill-switch item under "Owner steps".

**Suspected bugs and tooling gaps**
- **B1. The same stale-run risk as #410 elsewhere.** *Done in V6.7.1 (#418).*
  - `aq_cli._default_book_history_path`, which the reconcile tools use, takes the newest per-run file whatever the run's mode.
  - `scripts/sleeve_alpha_check.py` takes the latest segment of the cumulative file.

  Both should check `backtest_audit.member_book_runs` on the run's config.
- **B2. Side effects of Lean runs.** *Done in V6.7.1 (#419, `aq backtest --no-publish`).*
  - `aq backtest` unpins `ml/evaluation/readme_lean_run.json`, and rewrites the README, `development/research_results.md`, the charts and the `ml/evaluation/*.json` reports.
  - `aq evaluate --audit-backtest` re-renders the README sections too.

  A research run needs a no-publish mode. For now: snapshot the hashes, restore, rewrite the pin, and rerun `aq evaluate --lean-report`.
- **B3. Run configs are not frozen under the run's name.** *Done in V6.7.1 (#419, frozen under the run's name).* Lean's `code/` has no `config.json`. BT-R1's config existed only as `v6610_bt_r1.json` until it was copied to `ml/evaluation/run_configs/2026-11-20_12-07-55.json` by hand, and tools fall back to the current config without saying so. `aq backtest` should freeze it.
- **B4. Check the exposure split.** In BT-R1 the mean "Equity - Long Ratio" is 0.89, while the book holds at most 30% outside crypto. This is probably the cash-sweep ETF counted as equity; the audit should list the sweep separately.
- **B5. Coverage hook skipped.** *Done in V6.7.1 (the full coverage run of V6.7.1).* The V6.6.10 commit skipped the coverage hook; `evaluation/backtest_audit.py`, `aq_cli.py` and `evaluation/pipeline.py` changed after the last full run. Watch CI `python-tests` (100% gate) after the push.
- **B6. Hypothesis "too_slow" health checks.** *Done in V6.7.1 (#420, `aq test --light-hypothesis`).* They fail on the 4 GB PC under paging (the cost-model properties among them) and pass alone. Consider a lighter local profile.
- **B7. The old zip is still in git history (#411).** It holds the production weights; removing it needs a history rewrite and a force-push (owner).
- **B8. Unproven until their first real run:**
  - the `lowmem-proof` CI job (#398);
  - ~~the `example-models` release job and `aq models install` from a real release (#401)~~ *proved by the v6.7.1 release (2026-11-22)*;
  - `model-cycle.yml` (#402);
  - the proof backlog: 881, with the plan target at 0 (#403).
- **B9. #321 can close.** g0007 was a real local retrain on the 4 GB PC (#406), which is what #321 waited for.

-----
# Previous objective: V6.6.9 — the multi-asset model book back on the trusted path, a docs pass

**State (2026-11-17): COMPLETE, uncommitted** (the owner commits). Plan: `C:\Users\Blackhead\.claude\plans\now-for-the-next-velvet-codd.md`. Evidence: `ml/evaluation/v669/`; entries #382 to #397 in `development/Problems.md`. Verified on this PC: the full `aq test --coverage` (every module at 100%), the clean-checkout run (7,222 passed), `aq prove --regen-cases`, `mkdocs build --strict`, the notebooks check and the guards.

**What it did.**
- **The book:** the model book is back beside the crypto sleeve (70% crypto, 30% model book), installed by the owner's rule as "reinstated, not verified", on paper.
- **The research:** no trial survived R-SLEEVE2 (R-BOOK1: 12 optimizers; R-MIX1: 6 signal mixes; 26 new trials, N now 243). The candidate is b03: inverse-volatility ranks, every 20 sessions.
- **The pin:** Lean run `2026-11-16_16-25-28` is the new README pin, Sharpe 0.57 (the crypto sleeve alone was 0.65), and the engine reproduces it at 0.99999.
- **The rest:** a book optimizer, the default-off in-Lean mode, the model-stack retrain (`stack`), the scaler restore with pins, HRP and forex-sweep fixes, and the docs pass.

**Still open in this phase's own work:** only what needs a Codespace (the first real model retrain) or the keys (the paper period).

-----
# Owner steps still open
- **Commit V6.7.2** (`V6.7.2.1: ...`; 20 new files, the new `.gitignore` rule keeps the install backups out).
- **Rebuild the Docker images** before any paper or live deploy: V6.7.2 changed the live inputs (models, weights file, `config.json`). Skipped for this push (owner, 2026-11-28).
- **Tag:** none for this push (owner, 2026-11-28). The next tag publishes R-EX1's example sequence model.
- **`config.json` recipe:** *done 2026-11-28 (owner): `config.json` now trains g0008's recipe; the examples keep theirs (#437).*
- **The legacy mixture of experts:** wired in by owner override (#438), not verified; watch it on the forward record. A Docker rebuild carries it to a deploy.
- **The first g0006 decision:** `python scripts/model_book_decide.py --session D --out ml/cycle/g0006_D.csv --ledger <worktree>/forward/decisions.jsonl --generation g0006`, then push the branch (RUNBOOK "Research cycle").
- **Two decisions:** keep the model book at 30%? And should the kill switch's Sharpe, rank-IC, loss-streak, velocity and slippage triggers (off since V6.5.0 for a crypto sleeve) come back for a four-class book? Only the 15% drawdown lock and the 5% daily lock protect it now.
- bestpractices.dev: enter the remaining answers so the badge reads "passing" (#366).

# Open leads (untested; each needs a pre-registered round)
- **Crypto, new information, cell CS (fits the PC):** the taker-buy share of daily volume, Binance perpetual open interest and the long/short ratio, stablecoin supply growth as a market timer. x08 (idiosyncratic volatility) only as a new, counted trial.
- **Equity data that needs a key or payment** (analyst estimates, true short interest, option chains): your call. Nothing free covers them.

# When a Codespace can start again
1. *Done on the PC in V6.7.2 (g0008).* The next stack retrain is due before 2027-05-24 (the kill switch's 180 days).
2. `aq cycle retrain --host codespace --procedure k06`, from PowerShell, not Git Bash (#321).
3. `scripts/codespace_verify.ps1 -Start` on the final tree before a push.
Delete a DinD Codespace when its runs are pulled.

# Waiting on time (nothing to do until sessions pass)
- **Forward records (#299, #313, #319, #323).** `aq cycle status` weekly. Judge at 60 sessions (about the first week of February 2027) and again at 252. The observers are judged the same way, at zero capital.
- **k09's decision** is good for 25 sessions; the refresh every 20 is in RUNBOOK "Research cycle". A missed one reads `no_data`; it never fakes a record.
- **Closing entries.** #299 closes when the older ledger is judged at 60 sessions; #313 when `generations.jsonl` has run for 60; #319 and #323 also wait on a paper period, which needs a key. #301 is judged on the forward record.
- **GitHub disables a schedule after 60 days without repo activity.** `keepalive.yml` re-enables them monthly, but GitHub does not document that this resets the timer, so `aq cycle status` still warns.

# Your laptop (#321)
Since V6.6.10 a real retrain fits this PC: `aq cycle retrain --host local --procedure stack --memory-profile low`, started detached and resumable (`--resume`, `--list-runs`); g0007 took about two days, with a peak of 1.37 GB (#406). `aq cycle schedule install` is still open; k06 already failed (#315).

# Waiting on the Interactive Brokers and Coinbase keys
None of it can progress without an account. RUNBOOK "When the keys arrive" is the checklist, and the keys arrive together.
- **Crypto venue (#192, #312).** You assume Coinbase. Interactive Brokers can't fill crypto, Kraken is the fallback, and Coinbase direct is the only route for all 11 coins.
- **Paper period (#228, #319, #323).** `aq evaluate --paper-check --backtest-dir <paper run> --reference-dir backtests/<pinned run>`. The plumbing is proved without a broker; what still needs a key and 120 days is a real paper period.
- **IB field test (#338).** Real combo routing and fills, IB's margin against `options_margin_sizing`, assignment notices, IB chain quotes for the detector, the strategy selector on real outcomes, the live items of `aq paper-readiness`.
- **QuantConnect terms (to accept yourself).** Only if a candidate reaches the survivorship check; nothing is blocked now.

# Machine notes (not covered in AGENTS.md / `development/infrastructure.md`)

**On a workstation** (`aq hardware show` says so): run the suite, the coverage gate, the clean checkout and Lean locally; training takes the compute flags (`docs/guide/training-performance.md`); a Codespace only for what needs Linux. The notes below are for a **small machine** (the 4 GB dev PC until the new one arrives).

- Close ChatGPT / WhatsApp / Google Drive before heavy work (the 4 GB PC thrashes otherwise). One heavy job at a time, downloads included. A tree-wide `grep -r` is slow here; search `git ls-files` instead.
- The suite can only run on a Codespace; run `scripts/codespace_verify.ps1 -Start` on the final tree before a push (it found five failures the PC never showed). `aq verify --quick` is what fits the PC.
- A stopped DinD Codespace loses its `/tmp`, including the Lean image (the first start rebuilds it, about 8 minutes). Lean runs on a temporary DinD Codespace, deleted after use; the training Codespace `aq-Training-Ground-Fixed` is kept stopped, and a push to it needs `-CodeOnly` once `ml/` holds results there.
- The system Python's pip is broken: `.venv\Scripts\python.exe -m pip --python "C:\Program Files\Python314\python.exe" install --user --no-deps --no-build-isolation -e .`
- Data refresh without the 8 GB build: `scripts/data_append_refresh.py` (checked by `scripts/data_append_guard.py`), then `scripts/splice_holdout_dataset.py --build` and `--splice --compare-until <a label horizon before the old end>`. Wide roots: `data_wide/`, `data_crypto_wide/` (gitignored; `scripts/build_wide_root.py`, `build_wide_info.py`, `build_filing_signals.py`, `build_crypto_wide_root.py`).
- Windows shells: `gh codespace cp` needs forward-slash paths and, in Git Bash, `MSYS_NO_PATHCONV=1`; Git Bash also rewrites `/workspaces/...` arguments, which hangs `aq cycle retrain`, so run that from PowerShell. From Git Bash `scp -F` fails on a path with spaces in the ssh config: use PowerShell for `scp`/`ssh`. Never write `sed -i "s/\r$//"` or `tr -d "\r"` through PowerShell (the backslash is lost and it strips every `r`); put such a command in a script written with the Write tool. The git credential manager hangs on push: `git -c credential.helper= -c "credential.helper=!gh auth git-credential" push`.
- `config.json` is LF; `tests/` is not a package on CI (never `from tests.x import ...`); never `git checkout -- <file>` with uncommitted work.
