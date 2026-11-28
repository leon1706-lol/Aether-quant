# aether_quant

The reusable part of Aether Quant as one importable package, over every subsystem. A **facade**: each name is re-exported from the module the live algorithm and the offline tools use, so a library result and a live decision come from the same code.

```powershell
pip install aether-quant      # numpy and pandas only; every facade imports
aq hello                      # the shipped rule on 11 coins, with costs and overfitting checks
pip install -e .[research]    # extras: research (pyarrow, scipy, scikit-learn, statsmodels, httpx), notebooks, dashboard, live, train, docs, full
python examples/aether_quant_quickstart.py
python examples/aether_quant_cycle.py     # two generations hand over; no data, no network
```

Importing it never loads torch, Lean's `AlgorithmImports`, Redis, Postgres or the web stack. sklearn loads only for `fit_hgb_rank`, and scipy only for `compute_hrp_weights`.

| Module | What |
|---|---|
| `aether_quant.signals` | By job: `forward_returns`, `forward_rank_targets`, `quantile_returns`, `ic_decay`, `evaluate_signal`, `validate_signal_frame` (a `date, ticker, score` file's errors and warnings, `aq signal check`) |
| `aether_quant.sizing` | By job: `kelly_fraction`, `kelly_weights`, `realized_vol`, `volatility_target_weights`, `build_dynamic_position_sizing` |
| `aether_quant.neutrality` | By job: `estimate_betas`, `beta_neutralize`, `factor_neutralize`, `apply_book_neutrality` |
| `aether_quant.costs` | By job: `CostModel`, `LinearCostModel`, `SquareRootImpactModel`, `CompositeCostModel`, `coinbase_model`, `ib_equity_model`, `estimate_round_trip_cost_bps` |
| `aether_quant.backtest` | By job: `backtest`, `BacktestResult`, `summary_statistics`, `simulate_target_weights`, `simulate_rank_book` |
| `aether_quant.overfitting` | By job: `pbo`, `probabilistic_sharpe_ratio`, `deflated_sharpe_ratio`, `expected_max_sharpe`, `minimum_track_record_length`, `haircut_sharpe` |
| `aether_quant.samples`, `.hello` | The bundled Coinbase sample (`load_sample_prices`) and `aq hello` as a call (`run`, `render_text`, `render_html`) |
| `aether_quant.cycle` | `stack_plan`, `stack_stages` and `validate_plan_flags` (the model stack's retrain, checked against the trainers' own flags), The research cycle: `update_generation_shares`, `dynamic_generation_shares`, `repair_shares` (an invalid allocation made valid), `shrunk_sharpe`, `blend_generation_rows`, `GlidePolicy`, `decay_state`, `next_stage`, `share_cap`, `RoundSpec`, `ram_preflight`, `due_actions`, `resolve_session` (a late run still records its session), `build_trial_table` and the closed set of round builders |
| `aether_quant.training` | `purged_embargoed_folds`, `purge_label_overlap`, `assign_split`, `annual_windows`, `rank_inputs`, `fama_macbeth_ridge`, `build_table`, `residualise_signal`, `feature_group_ic`; training on a small machine: `memory_profile`, `estimate_peak_gb`, `sequence_window_index`, `gather_windows`, `read_csv_float32`, `process_memory_mb`; resumable runs: `start_record`, `mark_done`, `done_steps`, `find_resumable`, `list_runs`, `render_runs`; a queue of long runs, one after another (`run_queue`, `queue_add`, `queue_summary`, `start_queue_detached`, `aq queue`) |
| `aether_quant.models` | example models published with each release (trained on the bundled sample only; the project's own models are not published): `catalog`, `install`, `install_zip`, `load` (also any folder with an exported model), `score` (numpy, no torch; a lab export's own features through `lab_features_frame`), `zip_problems`, `production_collisions` |
| `aether_quant.lab` | The model lab (`aq lab`, `docs/guide/model-lab.md`): the feature registry (`catalog`, `resolve`, `build_wide`, `build_long`), datasets in the production layout (`build_dataset`, `label_splits`, `holdout_window`, `leakage_report`), a lab folder and its runs (`init_lab`, `new_model`, `train_run`, `list_runs`, `find_run`), judging them (`evaluate_run`, `compare_runs`, `model_card`, `run_sweep`, `sweep_pbo`, `explain_run`, `ablate_run`, `seed_stability`), `export_run` to the `aq models` format, data exploration (`data_info`, `explore`) and self-contained HTML (`page`, `svg_lines`, `svg_heatmap`). With torch, loaded on first use: the production networks (`AetherNet`, `AetherNetMultiTaskHorizons`, `AetherNetSequenceMultiTaskHorizons`), the ranking losses and the training utilities; V6.7.2: SAM, Lookahead and RAdam with `optimizer_step`, `EarlyStopMonitor` (daily IC over several heads), `SwaController` and `EpochStateWindow` (SWA around the best epoch), the mixture-of-experts rank heads (`MoEHead`, `load_balance_loss`, `install_moe_heads`) |
| `aether_quant.risk` | `target_path_class_conflicts`, `evaluate_kill_switch`, `build_dynamic_position_sizing`, `cap_target_weight`, `assess_drawdown_lock`, asset-class routing, forex and futures risk, RL sizing, `risk_controls` helpers, the manual lock overrides |
| `aether_quant.portfolio` | `apply_book_neutrality`, `build_rank_based_book`, tranches, class caps, the sleeve guard, `compute_hrp_weights`, the book optimizers (`optimizer_for`, `class_risk_parity`, `tilted_core`, `hrp_book`, `no_trade_band`, `ClassLossGuard`, ...), the model book as a definition (`parse_definition`, `row_for_session`, `holding_for_session`, `lean_session_row`, `session_scores`, `permit_model_book_row`), target weights, sleeves, options, financing, the T-bill sweep, crypto signals (`low_vol`, `lottery_max`, `amihud`, `funding_filtered_trend`, `regime_gate`) and filing signals (`similarity_table`, `announcement_proximity`, `opportunistic_buying`, `term_credit_timing`), book construction helpers |
| `aether_quant.execution` | `resolve_order_permission`, slippage, `build_net_edge_decision`, `reconcile_positions`, paper readiness, the secret scan, the order gate's limit-price and pending-order helpers, route-aware fees |
| `aether_quant.features` | Technical indicators, `cross_sectional_rank`, as-of beta labels, bond, FX, macro, options, cross-asset timing, wide-panel features |
| `aether_quant.evaluation` | `rank_ic_from_arrays`, `newey_west_t_stat`, Monte Carlo, Lean-exact statistics, PSR and deflated Sharpe, `simulate_rank_book`, `simulate_target_weights`, power analysis, impact |
| `aether_quant.research` | the model book's research (`load_score_table`, `composite_signal`-style tables, `pick_candidate`, `install_verdict`, `rank_ic_diagnostics`, `installed_score_tables`, and R-MOE1's `legacy_moe_table`, the regime experts' gate blend as a score table, and `combined_table`, two tables' mean daily rank), `read_dataset_columns` (a chunked read of the 800 MB dataset), `evaluate_signal`, `probability_of_backtest_overfitting`, `factor_spanning`, leakage and overfit audits, the trial registry and ledger (`project_deflation_inputs`: the project's N and trial variance, `aq trials`), `selection_gate`, `alpha_regression`; how a signal's alpha behaves (`alpha_report`: `ic_term_structure`, `half_life`, `ic_by_group`, `spread_after_costs`, `premia_exposure`, `breadth`); where a model stack loses information (`epoch_selection_report`, `selection_noise`, `epoch_wins`, `head_dispersion`, `gate_report`, `table_ic_report`, `legacy_moe_reachability`, `information_funnel`) and the stationary block bootstrap (`paired_block_bootstrap`, `sharpe_band`) |
| `aether_quant.regime`, `.topology`, `.moe`, `.liquidity`, `.analyzer` | `build_market_regime_vector`, `build_market_topology`, `build_gating_decision`, spread estimates, the market analyzer |
| `aether_quant.performance`, `.retraining`, `.notifications`, `.monitoring`, `.experience`, `.experts` | Triggers, `evaluate_retraining_plan`, validation gates, rollback, the model-artifact pins (`compute_artifact_pins`, `artifact_problems`), alert formatting, evaluation views, observation metrics |
| `aether_quant.data` | Keyless Coinbase candles (`fetch_daily_bars`, `bars_to_panel`). Parsers and tables: `first_filings_annual`, `fundamentals_table`, bar synthesis, membership, factors. Fetchers stay in `data_pipeline/`, filing text as hashed word counts (`hashed_counts`, `filing_tokens`, `count_cosine`) |
| `aether_quant.audit`, `.io`, `.inference` | The hash chain, finite-safe JSON, the numpy forward pass |
| `aether_quant.formal` | `targets`, `load_cases`, `decode_rational`: check a Python function against its verified model |

The README has [a worked example](../README.md#the-aether_quant-library). The [API reference](https://leon1706-lol.github.io/Aether-quant/reference/) documents every export, and `scripts/type_completeness.py` keeps each one fully annotated.

**License.** Apache-2.0 (`LICENSES/Apache-2.0.txt`, `NOTICE`), as is everything the wheel ships. The trading system around it is AGPL-3.0; see `LICENSING.md`.

**Left out on purpose.** `main.py` needs Lean's engine. Workers, queues, `monitoring/api_server.py` and network fetchers stay in their own modules. Training the networks needs torch (`aq cycle retrain`, `--memory-profile low` on a 4 GB machine); scoring with a trained or example model does not (`aether_quant.models`).

**Up to date.** A commit that adds a public function or class to a shipped package updates this package, or lists why it stays out: `scripts/library_gate.py` fails the pre-commit hook (`python scripts/install_hooks.py`) and CI's fast-guards otherwise. What stays out on purpose, with a reason, is in `tests/data/aether_quant_unexported.json`.

**Stability.** The public surface is pinned in `tests/data/aether_quant_api.json`; changing it is a deliberate update (`AQ_UPDATE_API_SNAPSHOT=1 aq test --meta`). Versions come from git tags through `setuptools_scm`.

**Caveat.** The wheel also installs the top-level packages it re-exports (`risk`, `portfolio`, `execution`, `features`, `evaluation`, ...). A project with its own package of the same name should keep the two apart.
