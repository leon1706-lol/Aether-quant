"""Training without the training stack: splits, purges, purged folds, yearly windows, ranked inputs, the walk-forward linear model, signal recipes, and what the models could know.
Also training on a small machine (V6.6.10): memory profiles and their estimate, lazy sequence windows, a float32 chunked reader and the process's peak memory,
and resumable runs: a run folder with its record and finished steps, the run to continue, and the list of runs."""

from evaluation.model_audit import audit_trial_ids, feature_group_ic, fundamental_coverage, group_table
from evaluation.walk_forward_linear import fama_macbeth_ridge, monthly_slope
from features.training_splits import annual_windows, assign_split, assign_split_series, centred_label, purge_label_overlap, purge_label_overlap_calendar, purged_embargoed_folds, rank_inputs
from portfolio.signal_construction import build_table, residualise_signal
from retraining.run_queue import (
    add as queue_add,
)
from retraining.run_queue import (
    load as load_queue,
)
from retraining.run_queue import (
    next_run as queue_next_run,
)
from retraining.run_queue import (
    pid_alive,
    run_queue,
)
from retraining.run_queue import (
    read_commands as read_queue_commands,
)
from retraining.run_queue import (
    recover as queue_recover,
)
from retraining.run_queue import (
    retry as queue_retry,
)
from retraining.run_queue import (
    runner_pid as queue_runner_pid,
)
from retraining.run_queue import (
    save as save_queue,
)
from retraining.run_queue import (
    start_detached as start_queue_detached,
)
from retraining.run_queue import (
    summary as queue_summary,
)
from retraining.run_resume import done_steps, find_resumable, is_finished, list_runs, mark_done, render_runs, start_record, update_record
from retraining.slicing import (
    MemoryProfile,
    estimate_peak_gb,
    gather_windows,
    log_peak,
    memory_profile,
    process_memory_mb,
    profile_summary,
    read_csv_float32,
    sequence_window_index,
)

__all__ = [
    "load_queue",
    "pid_alive",
    "queue_add",
    "queue_next_run",
    "queue_recover",
    "queue_retry",
    "queue_runner_pid",
    "queue_summary",
    "read_queue_commands",
    "run_queue",
    "save_queue",
    "start_queue_detached",
    "MemoryProfile",
    "annual_windows",
    "assign_split",
    "assign_split_series",
    "audit_trial_ids",
    "build_table",
    "centred_label",
    "done_steps",
    "estimate_peak_gb",
    "fama_macbeth_ridge",
    "feature_group_ic",
    "find_resumable",
    "fundamental_coverage",
    "gather_windows",
    "group_table",
    "is_finished",
    "list_runs",
    "log_peak",
    "mark_done",
    "memory_profile",
    "monthly_slope",
    "process_memory_mb",
    "profile_summary",
    "purge_label_overlap",
    "purge_label_overlap_calendar",
    "purged_embargoed_folds",
    "rank_inputs",
    "read_csv_float32",
    "render_runs",
    "residualise_signal",
    "sequence_window_index",
    "start_record",
    "update_record",
]
