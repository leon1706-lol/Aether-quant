# scripts

Tools run by hand, outside the runtime and the `aq` CLI. Most Lean-reading work is `aq evaluate` now; these are what remains.

**Record or tool (V6.6.7).** Every script here is a **tool** (still run), except the **records**: a past phase's chain, kept so its result can be rerun and never edited to give another one. The records are the "Past research chains" section, the `codespace_*_v*.sh` and `codespace_session_v*.sh` lifetimes, and the rows marked *(record)*. Every script is named in a table below (`tests/test_scripts_readme.py`), and every tool with a command line has a `--help` test (`tests/test_script_entry_points.py`).

## Verification and packaging

| Script | What it does |
|---|---|
| `clean_checkout_test.ps1`, `codespace_clean_checkout_test.sh` | CI's pytest with no gitignored files |
| `codespace_verify.ps1`, `codespace_verify.sh` | Every CI job on a Codespace |
| `new_pc_setup.ps1` | A new Windows machine (V6.7.3): `-Check` reports the tools, driver and WSL2; `-InstallTools` installs them with winget (you accept each license); `-Project` builds `.venv` from the hash-locked GPU set |
| `aq_webui_app.ps1` | The web UI as an app: starts `aq api` (port 8001) when it is not running and opens the UI in its own Edge or Chrome window; `-Stop` ends that API, `-NoWindow` starts it only |
| `make_webui_shortcut.ps1` | Puts the "Aether Quant" shortcut (with a drawn icon) on the Desktop; it runs `aq_webui_app.ps1` hidden |
| `wheel_smoke.py` | Imports every shipped module from an installed wheel, and runs each `aq <command> --help` |
| `test_badge.py`, `coverage_badge.py` | The README's test and coverage badges, from CI's JUnit and coverage reports (pages.yml publishes them) |
| `readme_freshness.py` | Every Backtest Statistics block with its date and run; fails on a stale one |
| `feature_parity_audit.py` | Every offline feature has a runtime twin (`--synthetic-only` needs no data) |
| `library_gate.py`, `install_hooks.py` | Every public name is in `aether_quant` or explained (the pre-commit hook and CI's fast-guards run it); the hook installer |
| `check_axioms.py`, `mutation_check.py` | The Lean theorems rest on the standard axioms only; changed comparisons and constants in seven safety modules, and how many the tests catch |
| `lock_requirements.py`, `scorecard_pins.py` | The hash-locked install sets in `requirements/lock/` (uv); every install pinned as the OpenSSF Scorecard reads it (pre-commit hook, fast-guards) |
| `coverage_misses.py` | The uncovered lines a coverage run left, by function and with context (AGENTS.md "Coverage: 100% after every commit") |
| `type_completeness.py` | Every callable `aether_quant` exports is fully annotated (CI typecheck) |
| `build_docs.py`, `build_notebooks.py`, `build_hello_sample.py`, `build_dashboard_demo.py` | The docs site's API pages, the tutorial notebooks, `aq hello`'s bundled sample and the dashboard's demo data |
| `backup_postgres.py` | `pg_dump` of the Postgres database into `state/backups/`, keeping the newest N |
| `field_test_services.py`, `field_services.sh` | Real Redis and Postgres as plain processes: events flow, a tampered row is found, each service stops and restarts under a running pipeline |

## Codespaces

| Script | What it does |
|---|---|
| `codespace_sync.ps1` | Push, pull, status and stop for the training Codespace, hash-verified |
| `codespace_lean_run.ps1`, `codespace_lean_dind.sh` | Lean on a temporary Docker-in-Docker Codespace: create, push, run, pull, delete |
| `codespace_lean_parallel.sh` | Several Lean runs at once, each in its own project copy |
| `codespace_engine_check.sh` | Builds the engine image and checks `GET /api/assets-status` |
| `codespace_prove.sh` | `aq prove --regen-cases` off a small PC |
| `codespace_keepalive.sh`, `codespace_status.sh`, `codespace_start_bg.sh`, `codespace_stop_jobs.sh` | Hold a session open; check, start and stop jobs |
| `codespace_mem*.sh`, `codespace_diag.sh`, `codespace_wf_*.sh` | Memory, diagnostics and walk-forward progress |
| `codespace_retrain_a.sh`, `codespace_retrain_b.sh` | Retrain: dataset and variants, then the winner's full stack |
| `codespace_session_v*.sh`, `codespace_research_v*.sh`, `codespace_*_v*.sh` | One Codespace lifetime for a past phase's chain, kept as its record |
| `codespace_grep.sh`, `codespace_run_tests.sh` | Read a Codespace log for step markers and failures; the suite on a Codespace |
| `codespace_final_session.sh`, `codespace_p53_eval.sh`, `codespace_pack_eval.sh`, `codespace_rebuild_then_b.sh`, `codespace_survival_test.sh`, `codespace_topology_retrain.sh`, `codespace_v664_extras.sh`, `active_baseline_swap.sh` | *(record)* single Codespace jobs of earlier phases |

## Data

| Script | What it does |
|---|---|
| `data_append_refresh.py`, `data_append_guard.py` | Append new bars; prove no stored row moved |
| `build_holdout_data.py`, `build_holdout_dataset.py`, `splice_holdout_dataset.py` | Holdout bars and a memory-bounded dataset splice |
| `build_wide_root.py`, `build_wide_info.py`, `build_crypto_wide_root.py`, `build_pre2013_root.py` | Research-only data roots (`build_wide_info.py` needs `AQ_SEC_CONTACT`) |
| `coinbase_listing_dates.py`, `refresh_universe_availability.py` | Listing dates; each asset's window from its zip |
| `fetch_cash_sweep_data.py`, `refresh_lean_interest_rate.py` | T-bill bars; Lean's risk-free file |
| `compare_datasets.py` | Diffs two dataset builds |

## Research cycle and forward records

| Script | What it does |
|---|---|
| `cycle_daily.py`, `cycle_decide.py`, `cycle_retrain.py`, `cycle_lean.py` | Behind `aq cycle` and its workflow |
| `daily_target_weights.py` | The day's weights for a paper run |
| `forward_ledger.py`, `extend_frozen_weights.py` | The forward ledger; a frozen rule's weights on new sessions |
| `freeze_run_config.py`, `vault_record.py` | Freeze a run's config; record a round in AetherVault |
| `build_trial_registry.py` | Every scored variant, for the deflated Sharpe's trial count |
| `build_filing_signals.py` | Earnings-release dates and year-on-year filing similarity from EDGAR, for the selection names (needs `AQ_SEC_CONTACT`, never stored) |
| `k09_decide.py` | k09's weights for one session (a forward observer); RUNBOOK "Research cycle" |
| `v664_write_rounds.py`, `v664_crypto_gbm.py`, `v664_register_observers.py`, `v664_eos_repin.py` | The V6.6.4 chain: the two pre-registered rounds, the crypto GBM trial, the observers, the EOS re-pin |
| `v669_book.py` | V6.6.9: the multi-asset model book from rules to install: `rules`, `score`, `placebo`, `gate`, `pbo`, `diagnostics`, `report`, `freeze`, `scores` (the installed models', needs the freeze), `verify`, `blend`, `configs` (the Lean run configs), `judge`, `install`. Logic in `evaluation/model_book_round.py` |
| `model_book_decide.py` | The model book's holding after one session as `ticker,weight`, refused on a changed model file or stale data or scores; `--ledger` appends the dated decision for g0006 |
| `check_artifact_pins.py` | Fails when an installed model file differs from `ml/artifact_pins.json`; `aq verify --quick` runs it |
| `ml_manifest.py` | SHA-256 of the installed models. Diff it across hosts and before a Lean run |
| `v672_research.py` | V6.7.2: the model-stack round. `rules` once, `resplit` (protocol P2), `train`/`score` per trial and seed, `screen-gate`, `confirm-gate`, `ensemble`, `winner`, `diagnose` (R-DIAG1), `overlay` (the g0008 retrain's config patch), `wf-scores`, `install4-ic`, `bt-s1`, `install4`, `example-models` (R-EX1), and R-MOE1's `moe-rules`, `moe-scores`, `moe-ic`, `moe-book` and `moe-verdict` (the legacy mixture of experts as one book trial). Logic in `evaluation/stack_round.py` and `evaluation/stack_diagnostics.py` |
| `v672_install.py` | V6.7.2, the owner override (#432): `experts` (refitted on the vintage's dataset), `models` (backs up, then replaces models, schemas, scaler, experts and dataset as one set), `book` (after a clean Lean run: weights file, config, registry vintage), `check` and `restore`. Not verified |
| `v6610_research.py` | V6.6.10: the multi-asset push's rules once (`rules`), then the verdicts R-LOSS1 (`loss-gate`), R-INSTALL3 (`install3`) and R-FLIP1 (`flip`) from the evidence files. Logic in `evaluation/multi_asset_round.py` |
| `lowmem_proof.py` | A synthetic dataset the size of the real one, the multitask and sequence trainers under `--memory-profile low`, each peak against a budget (CI's `lowmem-proof`) |
| `build_example_models.py` | The example models `aq models install` downloads: trained on the bundled sample only, zipped with a manifest of hashes (the release's `example-models` job); refuses a file whose hash is an installed model's |
| `formal_inventory.py` | Every public function of the trading and research paths: proved in Lean, excluded with a reason, or in a backlog that only shrinks (`formal/inventory.json`; pre-commit hook and fast-guards) |
| `model_cycle_row.py` | The weekly model cycle's row (`model-cycle.yml`): the pipeline's gate and the example models' hashes, once per session |

## Analysis and profiling

| Script | What it does |
|---|---|
| `lean_calibration.py`, `predict_sweep_bt1.py` | The simulator against a Lean run, mechanism by mechanism |
| `order_events_audit.py` | Fill rates and slippage from Lean's order events |
| `as_live_levers.py` | One-lever attribution of the as-live book |
| `gate_sweep.py`, `gate_sweep_score_stage.py`, `gate_research.py`, `gate_value_compare.py` | The rank book's gates |
| `overlap_vs_sharpe_analysis.py`, `promotion_gate_null_calibration.py`, `promotion_gate_null_gate_scheme.py` | What selection divergence costs; the promotion gate's null |
| `active_baseline.py`, `holdout_report.py` | The current models' as-live and idealized book on one split; the once-only holdout report |
| `build_legacy_probability.py`, `forex_keep_or_drop.py`, `prepare_v610_candidates.py`, `select_feature_subset.py`, `sleeve_alpha_check.py` | *(record)* rules R-CAL2, R-FX6, R-MODEL9, the V6.2.0 input subset and the V5.7.0 sleeve check |
| `make_variant_configs.py`, `compare_training_variants.py`, `model_candidate_research.py` | Retrain variants, picked on validation IC |
| `profile_inference.py`, `profile_subsystems.py` (`aq profile`), `profile_main_tick.py` | Hot-path timing |
| `lean_smoke/`, `lean_teardown_smoke/` | Option, futures and teardown code against Lean's sample data |

## Windows and Lean

- `run_lean_cli_windows.py`: used by `aq backtest` so Docker Desktop can read Lean's generated files. Don't invoke it directly.
- `render_lean_credentials.py`: Lean credentials from local secrets.

## Past research chains

`v610_research.py` through `v661_*.py`, and `*_research.py` for sleeves and crypto, are each phase's pre-registered chain, kept so its result can be rerun. Results are in [`development/research_results.md`](../development/research_results.md), and rules are in each `ml/evaluation/<phase>/`. New rounds go through `aq cycle research`.
