# formal

A Lake project (`AetherFormal`, Lean 4 + Mathlib) that models the pure Python functions the live order path and the
offline simulator share, proves their invariants, and computes differential test cases from the same models. The
folder is called `formal/` because "lean" already means the QuantConnect engine everywhere else in this repo.

## Setup (dev PC)

```powershell
cd formal
lake exe cache get          # Mathlib's prebuilt .olean files (~5 GB under formal/.lake/, never compiled here)
cd ..
aq prove                    # lake build AetherFormal
aq prove --regen-cases      # also rewrite aether_quant/_formal_cases/*.json (after any spec edit)
aq prove --check-sorry      # no Lean needed: fails on any sorry / admit
```

`lean-toolchain` pins Lean `v4.35.0`, the toolchain of the Mathlib release in `lakefile.toml` (`v4.35.0`). Close Docker
and other large apps first: elaborating a file that imports Mathlib takes 1-2 GB. If the cache unpack is interrupted,
`lake build` starts compiling Mathlib instead (hours); stop it and run `lake exe cache get` again until the
`.lake/packages/mathlib/.lake/build/lib/lean/Mathlib` olean count matches the `.lean` count.

## Method

Each model is generic over an ordered field (`[Field α] [LinearOrder α] [IsStrictOrderedRing α]`), so one proof covers
`ℚ` and `ℝ` (`Real.lean` restates the headline theorems at `ℝ`). `GenCases.lean` runs the models at `ℚ` (exact
arithmetic) on seeded pseudo-random inputs plus fixed edge cases and writes `aether_quant/_formal_cases/<target>.json`;
`tests/test_formal_differential_<target>.py` runs the Python function on the same inputs and compares (tolerance
1e-12 / 1e-9 relative, exact for strings and booleans). `tests/test_formal_cases_drift.py` fails when a spec changed
after its cases were generated. CI runs the differential tests (no Lean needed); `aq prove` runs locally.

**Scope.** The proofs cover the algorithm over ordered fields. IEEE rounding is covered by the differential tolerance,
NaN / inf by `tests/test_v643_formal_findings.py` (the Python guards). No NaN guard is ever removed on the strength of a
proof over ℝ. Out of scope: HRP (scipy linkage) and the rank-book simulator as a whole (it reuses the verified
book-construction and neutrality functions).

## Theorem index

| Spec | Python | Theorems |
|---|---|---|
| `OrderGate.lean` | `execution/order_gate.py` | `observation_never`, `unknown_never`, `permit_iff`, `risk_lock_blocks`, `cash_sweep_never_in_observation`, `resolveRuntimeMode_ne_other`, `resolveBps_nonneg`, `resolveBps_le`, `slippageAmount_nonneg`, `fill_slippage_bounded` |
| `HashChain.lean` | `audit/hash_chain.py` | `verify_ok_iff`, `verifyFrom_shape`, `verifyFrom_index_minimal`, `valid_append_one`, `valid_mem`, `payload_tamper_detected`, `delete_detected`, `truncation_undetected` (finding) |
| `BookNeutrality.lean` | `portfolio/book_neutrality.py` | `neutralize_shrinks` (shrink-only, sign-preserving, symbols kept), `name_cap`, `neutralize_gross`, `sector_cap_after_capSectors`, `sector_cap_with_reapply`, `dollarNeutral_balanced`, `grossCap_balanced`, `sector_cap_counterexample` (finding), `old_clip_flips_shorts` (finding) |
| `BookConstruction.lean` | `portfolio/book_construction.py` | `ceilDiv_bounds`, `tranche_gross_sum`, `partialAdjust_gross`, `partialAdjust_within_cap`, `combine_gross`, `classCap_outside`, `classCap_per_name`, `classCap_gross`, `selectBook_lengths`, `selectBook_long_only`, `selectBook_members`, `selectBook_disjoint` |
| `RiskControls.lean` | `risk_controls.py` | `capTargetWeight_within`, `capTargetWeight_no_flip`, `capTargetWeight_shrinks`, `capTargetWeight_blocked_iff`, `capTargetWeight_nonfinite`, `drawdownLock_monotone`, `drawdownLock_total_first`, `incremental_lands_on_target` |
| `KillSwitch.lean` | `risk/kill_switch.py` | `disabled_never_trips`, `tripped_iff`, `critical_iff`, `triggers_monotone`, `confirm_bars` |
| `PositionSizing.lean` | `risk/position_sizing.py` | `topologyMult_mem`, `rankMult_mem`, `costMult_mem`, `costMult_amplifies_when_misconfigured` (finding), `size_le_cap`, `size_no_flip`, `size_nonfinite`, `old_negative_product_escapes_cap` (finding) |
| `CostModel.lean` | `execution/cost_model.py` | `fillFee_between`, `roundTripCost_mono_commission`, `roundTripCost_mono_floor`, `edge_median_zero`, `edge_antisymmetric`, `passes_fail_open`, `passes_mono_cost` |
| `Reconciliation.lean` | `execution/reconciliation.py` | `report_sound`, `report_disjoint`, `report_partition`, `maxDrift_bounds`, `matched_within_tolerance` |
| `SleeveGuard.lean` | `portfolio/sleeve_guard.py` | `trailingDrawdown_nonneg`, `trailingDrawdown_nonpos_lookback`, `trailingDrawdown_le_losses` |
| `JsonSafety.lean` | `json_safety.sanitize_json_finite` | `sanitize_finite`, `sanitize_idem`, `sanitizeObj_keys` |
| `GenerationBlend.lean` | `portfolio/generation_blend.py` | the ladder: shares never negative, never above one in total, and a generation off the book holds nothing |
| `GenerationGlide.lean` | `portfolio/generation_blend.py` | the dynamic glide: `step_eq_blend`, `step_nonneg`, `step_le_cap`, `step_sum_le_one`, `step_at_target`, `retire_sum_le_one`, `shrunk_between` |
| `Admission.lean` | `evaluation/generation_registry.py` | R-ADMIT1 (Problems #335): `tier_none_never_capital`, `off_book_holds_nothing`, `retired_absorbing`, `rejected_absorbing`, `dying_leaves_the_book`, `tier_none_never_ramps`, `no_selection_no_ramp`, `lifted_cap_only_for_tier2` |
| `SessionResolve.lean` | `evaluation/forward_ledger.resolve_session` | a late run records its session (Problems #332): `best_mem`, `best_le`, `best_newest`, `best_none_iff`, `resolve_default`, `resolve_override` |
| `HoldoutOnce.lean` | `evaluation/research_cells.record_holdout_read` | a holdout is read once: `record_refuses_a_cell_already_read`, `record_adds_the_cells`, `second_read_refused`, `fresh_cells_are_readable`, `families_isolated` |
| `AccountOverrides.lean` | `execution/accounts.apply_risk_overrides` | an account only tightens (V6.6.5, Problems #349): `lower_never_loosens`, `higher_never_loosens`, `looser_lower_refused`, `looser_higher_refused`, `unset_base_accepts`, `flag_only_off`, `mode_never_raised` |
| `Authorize.lean` | `monitoring/auth.authorize` | never above a role or outside a scope (V6.6.5, #350): `never_above_role`, `never_outside_scope`, `anonymous_never_writes`, `anonymous_reads_only_when_auth_is_off`, `monotone_in_role` |
| `RlSizing.lean` | `risk/rl_sizing.py` | V6.6.7 (#368): `clamp_within`, `invalid_bounds_noop` (finding), `nonfinite_low_noop`, `shrink_only`, `guard_off_allows`, `nonpos_window_reads_one_bar` (finding), `window_is_suffix` |
| `ModelBookGuard.lean` | `portfolio/model_book.permit_model_book_row` | V6.6.9 (#394): the in-Lean model book sends a row only with the pinned models, finite weights and models inside their age limit: `permit_iff`, `pins_required`, `finite_required`, `age_required`, `all_checks_permit` |
| `DrawdownGuard.lean` | `evaluation/generation_ledger._max_drawdown` | V6.6.7 (#369): `dd_nonneg`, `dd_le_one`, `dd_mono_append`, `trip_latches`, `nonfinite_trips` (finding) |
| `BacktestGate.lean` | `retraining/backtest_gate.py` | V6.6.7 (#370): `passes_iff`, `missing_candidate_fails` (finding), `invalid_threshold_fails` (finding), `mono_candidate`, `mono_threshold` |
| `AutoRollback.lean` | `retraining/auto_rollback.py` | V6.6.7 (#371): `rollback_needs_all`, `disabled_never_rolls_back`, `target_sound`, `target_is_first` |
| `PremiaCaps.lean` | `portfolio/premia_signals._apply_weight_caps` | V6.6.7 (#372): `clip_good`, `capAll_good` (within its cap, no larger, never flips), `capAll_gross`, `class_cap_after_its_step` |
| `Rebalance.lean` | `portfolio/target_weights.rebalance_deltas` | V6.6.7 (#373): `no_overshoot`, `reduction_shrinks`, `close_is_reduction`, `through_zero_is_not_a_reduction` (finding), `nav_nonpos_no_order` |
| `CashSweep.lean` | `portfolio/cash_sweep.py`, `portfolio/class_sleeve.resize_below_minimum` | V6.6.7 (#374): `target_nonneg`, `target_le_max`, `anti_mono_margin`, `anti_mono_reserve_margin`, `value_nonneg` (finding), `nonfinite_minimum_blocks` (finding) |
| `DynamicTargets.lean` | `portfolio/generation_blend.py` | V6.6.7 (#375): `fill_le_cap`, `fill_names`, `repair_nonneg`, `repair_sum_le` (finding) |
| `ForexCap.lean` | `risk/forex_risk.cap_forex_target_to_book_weight` | V6.6.7 (#376): `abs_le_book`, `sign_kept`, `shrinks`, `idempotent`, `nonfinite_zero` |
| `VolTarget.lean` | `risk/vol_target.py` | V6.6.7 (#376): `uniform_scale`, `gross_le_leverage`, `target_zero_flat` (finding) |
| `NoTradeBand.lean` | `portfolio/book_optimizer.no_trade_band` | V6.6.10: `value_mem`, `value_idem`, `bandRow_idem` (applying the band twice is applying it once), `no_zero`, `dropped_goes` |
| `PaperLossGuard.lean` | `portfolio/book_optimizer.paper_loss_guard` | V6.6.10: `guard_iff`, `short_record_blocks`, `nonpos_lookback_blocks`, `mono_max_loss`, `no_loss_passes` |
| `MultiAssetRules.lean` | `evaluation/multi_asset_round.py` | V6.6.10, R-FLIP1 / R-INSTALL3 / R-LOSS1: `flip_iff`, `no_survivor_no_flip`, `unclean_run_no_flip`, `floor_bounds`, `lean_mono`, `shares_sum`, `install3_needs_the_ic`, `install3_needs_a_clean_run`, `control_never_survives` |
| `StackRules.lean` | `evaluation/stack_round.py` | V6.7.2, R-STACK1 / R-INSTALL4 / R-EX1 and their exact statistics: `never_beats_itself`, `no_bar_fails`, `band_le_cap`, `install_needs_the_ic`, `install_needs_a_clean_run`, `installed_sharpe_floor`, `example_never_beats_itself`, `winner_nil`, `pathStep_lt`, `pctRank_singleton`, `percentile_singleton`, `sharpeSq_nonneg` |
| `StackDiagnostics.lean` | `evaluation/stack_diagnostics.py` | V6.7.2, R-DIAG1's exact parts: `argmaxFirst_nil`, `epochWins_nil`, `flat_constant_date` (the entropy and the standard deviations are not modelled) |
| `WindowIndex.lean` | `retraining/slicing.sequence_window_index` | V6.6.10, the lazy sequence windows: `window_length`, `window_causal` (no look-ahead), `window_same_ticker`, `self_mem` |
| `Kelly.lean` | `risk/kelly.kelly_fraction` | V6.6.10: `within_cap`, `zero_without_variance`, `zero_without_fraction`, `nonneg_of_mean`, `mono_mean` |
| `InverseVolShare.lean` | `evaluation/model_book_round.inverse_vol_share` | V6.6.10: `share_pos`, `share_lt_one`, `shares_sum`, `antitone_model` |
| `BookGuards.lean` | `portfolio/book_optimizer.drop_classes`, `class_gross`, `stress_scaler` | V6.6.10: `dropped_class_holds_nothing`, `kept_unchanged`, `gross_nonneg`, `class_gross_nonneg`, `stress_never_raises`, `missing_ratio_unchanged` |
| `SharpeClauses.lean` | `evaluation/premia_research.passes_sharpe_clauses` | V6.6.10: `missing_fails`, `passes_iff`, `mono_sharpes`, `antitone_floors` |
| `Real.lean` | the headline theorems above | restated at `ℝ` |

## Findings

- **Sector cap after the dollar step:** a sector holding a long and a short can end above `sector_max_net_weight`
  (`sector_cap_counterexample`). New option `phase_v2.portfolio_book.neutrality.reapply_sector_cap_after_dollar_neutral`
  (default `false`) makes the cap hold at the end (`sector_cap_with_reapply`).
- **Non-positive per-name cap:** zeroed the book (0) or made every weight a long of |cap| (< 0); now skipped like the
  other caps.
- **`cap_target_weight(NaN)`** came out as a full short of the remaining capacity; **a NaN base target** sized to NaN; **a
  negative multiplier product** escaped `max_position_weight` on the wrong side; **`trailing_drawdown(lookback=0)`** read
  the whole history. All fixed fail-safe.
- **Hash-chain truncation** is invisible to `verify_chain`; `expected_tail_hash` anchors it.
- **Sizing bounds:** an RL band with `min > max` amplified a shrink-only size, a window below one bar read the whole history, and a zero volatility target left the book unscaled (#368, #376).
- **Guards that failed open:** the generation drawdown guard on a NaN return, the retraining gate on a missing candidate return or a NaN threshold, and auto-rollback on the string `"false"` (#369-#371).
- **Signs and order:** a negative cap flipped the premia book to shorts, an order through zero was sorted as a reduction, and a loss past 100% made the strategy value negative (#372-#374).
- **Allocation:** a damaged generation allocation was kept as it was (#375).

Every one is fixed fail-safe with defaults unchanged.

## The inventory (V6.6.10)

`formal/inventory.json` classifies every public function of the trading and research paths (`risk/`, `portfolio/`, `execution/`,
`features/`, `evaluation/`, `retraining/`, `inference/`, `moe/`, `regime/`, `topology/`, `json_safety.py`, `risk_controls.py`):
`spec:<Target>`, `excluded:<reason>` (I/O, orchestration, CLI and the like, with nothing to prove), or `backlog` (pure numeric, no
spec yet). `scripts/formal_inventory.py` fails on an unclassified function and on a backlog above `BACKLOG_CEILING`, which only
goes down; it runs in the pre-commit hook and in CI's fast-guards. `python scripts/formal_inventory.py --report` gives the counts.

## Checks beyond the build

- **`aq prove --check-sorry`** and `tests/test_formal_no_sorry.py` (in the suite, so on every platform): no `sorry`; every spec imported by `AetherFormal.lean`; every spec with a row above.
- **`scripts/check_axioms.py`** asks Lean for `#print axioms` of every theorem and fails on anything beyond `propext`, `Classical.choice`, `Quot.sound`. The one exception is `native_decide` in `counter_net` and `sector_cap_counterexample`, the computed sector-cap finding, named in the script.
- **`.github/workflows/formal.yml`** runs the build, the sorry scan, the regenerated cases against the committed ones and the axiom check on `formal/**`, on the Python files the specs model, and monthly.

## Adding a target

1. `AetherFormal/<Name>.lean`: the model, branch for branch like the Python, and its theorems (no `sorry`).
2. Import it in `AetherFormal.lean` and add a generator to `GenCases.lean` (`all`).
3. `tests/test_formal_differential_<target>.py`, registered in the `formal` bucket of `aq_cli.py`, and the target in
   `tests/test_formal_cases_drift.py`.
4. `aq prove --regen-cases` (twice: the second run must leave `git diff` clean), then `aq test --formal`. Add the modelled Python file to `formal.yml`'s `paths`.
5. A row in the theorem index above, and the target count in `scripts/wheel_smoke.py` (`check_library`'s `formal` check).
