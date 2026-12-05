"""The retraining package. Its public names load on first use (PEP 562), so `import retraining.compute` (and `aq --help`) does not
import pandas, the registry client and the vault tooling that most commands never touch."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:

    from .artifacts import (
        ACTIVE_ARTIFACT_FILES,
        ALL_TRACKED_FILES,
        OPTIONAL_GATING_FILES,
        OPTIONAL_MULTITASK_FILES,
        OPTIONAL_SEQUENCE_FILES,
        OPTIONAL_STRATEGY_SELECTOR_FILES,
        OPTIONAL_TOPOLOGY_FILES,
        REQUIRED_CANDIDATE_FILES,
        candidate_dir,
        check_gating_artifacts,
        check_multitask_artifacts,
        check_required_artifacts,
        check_sequence_artifacts,
        check_strategy_selector_artifacts,
        check_topology_artifacts,
        compute_artifact_hashes,
        copy_backtest_report_to_active,
        copy_candidate_to_active,
        restore_active_from_version,
    )
    from .backtest_gate import compare_backtests
    from .lean_backtest import find_lean_binary, run_lean_backtest
    from .planning import (
        cooldown_remaining_seconds,
        evaluate_retraining_plan,
        min_observations_satisfied,
        select_candidate_trigger,
    )
    from .postgres_registry import (
        count_experience_events,
        ensure_schema,
        fetch_active_model_version,
        fetch_latest_candidate_version,
        fetch_latest_retraining_event,
        fetch_model_version,
        fetch_recent_retraining_events,
        fetch_retraining_event,
        fetch_rollback_candidates,
        fetch_stale_active_events,
        insert_model_version,
        insert_retraining_event,
        promote_model_version,
        update_model_version_status,
        update_retraining_event_status,
    )
    from .status_export import build_status_view, write_status_file
    from .validation_gate import compute_overfitting_gap, evaluate_validation_gate
    from .vault_client import commit_candidate_to_vault, parse_vault_commit_hash, run_av_command
    from .vault_commands import build_av_add_command, build_av_commit_command, build_av_push_command, build_commit_plan
    from .worker import RetrainingWorker


_EXPORTS = {
    "ACTIVE_ARTIFACT_FILES": ".artifacts",
    "ALL_TRACKED_FILES": ".artifacts",
    "OPTIONAL_GATING_FILES": ".artifacts",
    "OPTIONAL_MULTITASK_FILES": ".artifacts",
    "OPTIONAL_SEQUENCE_FILES": ".artifacts",
    "OPTIONAL_STRATEGY_SELECTOR_FILES": ".artifacts",
    "OPTIONAL_TOPOLOGY_FILES": ".artifacts",
    "REQUIRED_CANDIDATE_FILES": ".artifacts",
    "candidate_dir": ".artifacts",
    "check_gating_artifacts": ".artifacts",
    "check_multitask_artifacts": ".artifacts",
    "check_required_artifacts": ".artifacts",
    "check_sequence_artifacts": ".artifacts",
    "check_strategy_selector_artifacts": ".artifacts",
    "check_topology_artifacts": ".artifacts",
    "compute_artifact_hashes": ".artifacts",
    "copy_backtest_report_to_active": ".artifacts",
    "copy_candidate_to_active": ".artifacts",
    "restore_active_from_version": ".artifacts",
    "compare_backtests": ".backtest_gate",
    "find_lean_binary": ".lean_backtest",
    "run_lean_backtest": ".lean_backtest",
    "cooldown_remaining_seconds": ".planning",
    "evaluate_retraining_plan": ".planning",
    "min_observations_satisfied": ".planning",
    "select_candidate_trigger": ".planning",
    "count_experience_events": ".postgres_registry",
    "ensure_schema": ".postgres_registry",
    "fetch_active_model_version": ".postgres_registry",
    "fetch_latest_candidate_version": ".postgres_registry",
    "fetch_latest_retraining_event": ".postgres_registry",
    "fetch_model_version": ".postgres_registry",
    "fetch_recent_retraining_events": ".postgres_registry",
    "fetch_retraining_event": ".postgres_registry",
    "fetch_rollback_candidates": ".postgres_registry",
    "fetch_stale_active_events": ".postgres_registry",
    "insert_model_version": ".postgres_registry",
    "insert_retraining_event": ".postgres_registry",
    "promote_model_version": ".postgres_registry",
    "update_model_version_status": ".postgres_registry",
    "update_retraining_event_status": ".postgres_registry",
    "build_status_view": ".status_export",
    "write_status_file": ".status_export",
    "compute_overfitting_gap": ".validation_gate",
    "evaluate_validation_gate": ".validation_gate",
    "commit_candidate_to_vault": ".vault_client",
    "parse_vault_commit_hash": ".vault_client",
    "run_av_command": ".vault_client",
    "build_av_add_command": ".vault_commands",
    "build_av_commit_command": ".vault_commands",
    "build_av_push_command": ".vault_commands",
    "build_commit_plan": ".vault_commands",
    "RetrainingWorker": ".worker",
}

__all__ = [
    "ACTIVE_ARTIFACT_FILES",
    "ALL_TRACKED_FILES",
    "OPTIONAL_GATING_FILES",
    "OPTIONAL_MULTITASK_FILES",
    "OPTIONAL_SEQUENCE_FILES",
    "OPTIONAL_STRATEGY_SELECTOR_FILES",
    "OPTIONAL_TOPOLOGY_FILES",
    "REQUIRED_CANDIDATE_FILES",
    "candidate_dir",
    "check_gating_artifacts",
    "check_multitask_artifacts",
    "check_required_artifacts",
    "check_sequence_artifacts",
    "check_strategy_selector_artifacts",
    "check_topology_artifacts",
    "compute_artifact_hashes",
    "copy_backtest_report_to_active",
    "copy_candidate_to_active",
    "restore_active_from_version",
    "compare_backtests",
    "find_lean_binary",
    "run_lean_backtest",
    "cooldown_remaining_seconds",
    "evaluate_retraining_plan",
    "min_observations_satisfied",
    "select_candidate_trigger",
    "count_experience_events",
    "ensure_schema",
    "fetch_active_model_version",
    "fetch_latest_candidate_version",
    "fetch_latest_retraining_event",
    "fetch_model_version",
    "fetch_recent_retraining_events",
    "fetch_retraining_event",
    "fetch_rollback_candidates",
    "fetch_stale_active_events",
    "insert_model_version",
    "insert_retraining_event",
    "promote_model_version",
    "update_model_version_status",
    "update_retraining_event_status",
    "build_status_view",
    "write_status_file",
    "compute_overfitting_gap",
    "evaluate_validation_gate",
    "commit_candidate_to_vault",
    "parse_vault_commit_hash",
    "run_av_command",
    "build_av_add_command",
    "build_av_commit_command",
    "build_av_push_command",
    "build_commit_plan",
    "RetrainingWorker",
]



def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_EXPORTS})
