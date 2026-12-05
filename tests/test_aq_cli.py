"""Tests for aq_cli.py — the `aq` convenience CLI.

Conventions: no test classes, module-level helpers. Subprocess-wrapping
commands are tested by mocking aq_cli._run (the single choke point every
subprocess-based subcommand funnels through) and asserting the exact argv
built - never actually shelling out. trade-lock is tested via its own real
logic (risk.manual_override), same as tests/test_manual_override.py. fetch
is the second in-process exception (calls data_pipeline.fetch directly, no
subprocess) - tested here as wiring-only, with aq_cli.fetch_adhoc_asset
patched; its real logic (yfinance never touched, correct Lean paths,
config.json read-modify-write) is covered by tests/test_fetch.py instead.

`cmd_test` is the one exception to the `_run` choke point: it needs
captured (not just streamed) output to parse the pass/fail count for the
README badge, so it funnels through `_run_captured` instead - tests for it
must mock that function specifically, never `_run` (which `cmd_test` no
longer calls at all). Mocking the wrong one doesn't fail loudly - it lets a
real, full recursive `pytest tests/` subprocess run instead, which is
exactly the bug this comment exists to prevent from being reintroduced.
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import aq_cli


@pytest.fixture(autouse=True)
def _no_real_lean_report():
    """`aq backtest` runs the Lean report over the real backtests/ folder afterwards; these tests only check the CLI
    wiring (tests/test_lean_report.py covers the report itself)."""
    with patch("aq_cli._run_lean_report", return_value=0) as report:
        yield report


@pytest.fixture(autouse=True)
def _no_real_doc_facts_sync(request):
    """A full `aq test` rewrites the repository's doc facts through `git ls-files`; under test neither may happen."""
    if request.node.name.startswith("test_doc_facts_sync"):
        yield
        return
    with patch("aq_cli._sync_doc_facts_best_effort"):
        yield


def test_doc_facts_sync_leaves_the_real_docs_alone_for_a_scratch_readme(tmp_path):
    with patch("aq_cli.README_PATH", tmp_path / "README.md"), patch("docs_facts.sync_docs") as sync:
        aq_cli._sync_doc_facts_best_effort()
    sync.assert_not_called()


def test_doc_facts_sync_never_fails_the_test_run(capsys):
    with patch("docs_facts.compute_facts", side_effect=OSError("no config")), patch("docs_facts.tracked_docs", return_value=[]):
        aq_cli._sync_doc_facts_best_effort()
    assert "docs facts not refreshed" in capsys.readouterr().err


@pytest.fixture(autouse=True)
def _no_real_readme_refresh():
    """`aq backtest` / `aq evaluate` re-render the repository's README afterwards; under test that rewrote its render
    stamps on every run (V6.4.3). Tests that check the refresh patch it themselves."""
    with patch("aq_cli._refresh_readme_evaluation_sections"):
        yield


def _parse_and_dispatch(argv: list[str], run_mock: MagicMock) -> int:
    parser = aq_cli.build_parser()
    args = parser.parse_args(argv)
    with patch("aq_cli._run", run_mock):
        return args.func(args)


def test_backtest_runs_the_lean_report_for_the_newest_run(_no_real_lean_report, tmp_path):
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image", return_value=True
    ), patch("generate_backtest_report.update_readme_from_latest_backtest", return_value=False), patch(
        "aq_cli._resolve_lean_run_dir", return_value=tmp_path
    ), patch("aq_cli._refresh_readme_evaluation_sections"):
        assert _parse_and_dispatch(["backtest"], run_mock) == 0
    _no_real_lean_report.assert_called_once()
    assert _no_real_lean_report.call_args.args[2] == tmp_path
    assert _no_real_lean_report.call_args.kwargs == {"pin": False}


def test_backtest_survives_a_failing_lean_report(_no_real_lean_report, tmp_path):
    _no_real_lean_report.side_effect = RuntimeError("boom")
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image", return_value=True
    ), patch("generate_backtest_report.update_readme_from_latest_backtest", return_value=False), patch(
        "aq_cli._resolve_lean_run_dir", return_value=tmp_path
    ), patch("aq_cli._refresh_readme_evaluation_sections"):
        assert _parse_and_dispatch(["backtest"], MagicMock(return_value=0)) == 0


def test_train_wraps_plain_train_py():
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._train_gating_only", return_value=0), patch(
        "aq_cli._train_multitask_only", return_value=0
    ), patch("aq_cli._train_sequence_only", return_value=0):
        _parse_and_dispatch(["train"], run_mock)

    assert run_mock.call_args.args[0] == [sys.executable, "train.py"]


def test_train_bare_chains_gating_multitask_sequence_after_train_py():
    # A fully bare `aq train` (no scope flag) genuinely trains everything -
    # baseline+experts via train.py, then gating/multitask/sequence via
    # their own --X-only helpers, each installing straight into active ml/.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train"])

    with patch("aq_cli._run", run_mock), patch(
        "aq_cli._train_gating_only", return_value=0
    ) as gating_mock, patch("aq_cli._train_multitask_only", return_value=0) as multitask_mock, patch(
        "aq_cli._train_sequence_only", return_value=0
    ) as sequence_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    # V6.6.10: each chained trainer gets the version id kept in the run's record (so a resumed step reuses its folder)
    gating_mock.assert_called_once()
    multitask_mock.assert_called_once()
    sequence_mock.assert_called_once()
    assert gating_mock.call_args.kwargs["version_id"].startswith("gating-only-") and sequence_mock.call_args.kwargs["resume"] is False


def test_train_bare_stops_after_train_py_failure_without_chaining():
    run_mock = MagicMock(return_value=1)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train"])

    with patch("aq_cli._run", run_mock), patch("aq_cli._train_gating_only") as gating_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    gating_mock.assert_not_called()


def test_train_bare_stops_after_gating_failure_without_running_multitask(capsys):
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train"])

    with patch("aq_cli._run", run_mock), patch("aq_cli._train_gating_only", return_value=1), patch(
        "aq_cli._train_multitask_only"
    ) as multitask_mock, patch("aq_cli._train_sequence_only") as sequence_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    multitask_mock.assert_not_called()
    sequence_mock.assert_not_called()
    assert "stopped after gating training failed" in capsys.readouterr().err


def test_train_bare_stops_after_multitask_failure_without_running_sequence():
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train"])

    with patch("aq_cli._run", run_mock), patch("aq_cli._train_gating_only", return_value=0), patch(
        "aq_cli._train_multitask_only", return_value=1
    ), patch("aq_cli._train_sequence_only") as sequence_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    sequence_mock.assert_not_called()


def test_train_dataset_only_does_not_chain_gating_multitask_sequence():
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--dataset-only"])

    with patch("aq_cli._run", run_mock), patch("aq_cli._train_gating_only") as gating_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    gating_mock.assert_not_called()


def test_train_walk_forward_does_not_chain_gating_multitask_sequence():
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--walk-forward"])

    with patch("aq_cli._run", run_mock), patch("aq_cli._train_gating_only") as gating_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    gating_mock.assert_not_called()


def test_train_dataset_only_flag():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["train", "--dataset-only"], run_mock)

    assert run_mock.call_args.args[0] == [sys.executable, "train.py", "--dataset-only"]


def test_train_walk_forward_flag():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["train", "--walk-forward"], run_mock)

    command = run_mock.call_args.args[0]
    assert command[:3] == [sys.executable, "train.py", "--walk-forward"]
    assert command[3] == "--run-id-file" and command[4].endswith("walk_forward_run_id"), "V6.6.10: the run's folder keeps the walk-forward's id"


def test_train_walk_forward_passes_through_step_days_and_mode():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["train", "--walk-forward", "--step-days", "90", "--mode", "rolling"], run_mock)

    assert run_mock.call_args.args[0][:7] == [
        sys.executable,
        "train.py",
        "--walk-forward",
        "--step-days",
        "90",
        "--mode",
        "rolling",
    ]


def test_train_walk_forward_is_mutually_exclusive_with_dataset_only():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["train", "--walk-forward", "--dataset-only"])
        raise AssertionError("expected SystemExit from argparse mutual exclusion")
    except SystemExit:
        pass


def test_train_flags_are_mutually_exclusive():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["train", "--dataset-only", "--init-only"])
        raise AssertionError("expected SystemExit from argparse mutual exclusion")
    except SystemExit:
        pass


def test_train_gating_only_invokes_train_gating_py_with_generated_version_id():
    # --gating-only doesn't funnel through the plain train.py argv-building
    # path - it shells out to train_gating.py separately (see
    # aq_cli._train_gating_only), so it's tested on its own rather than via
    # _parse_and_dispatch's simple argv assertion.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--gating-only"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    argv = run_mock.call_args.args[0]
    assert argv[:2] == [sys.executable, "train_gating.py"]
    assert argv[2:] == ["--version-id", "gating-only-fixed-uuid"]
    assert copy_mock.call_count == 3


def test_train_gating_only_propagates_trainer_failure_without_copying():
    run_mock = MagicMock(return_value=1)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--gating-only"])

    with patch("aq_cli._run", run_mock), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    copy_mock.assert_not_called()


def test_train_gating_only_leaves_active_ml_unchanged_when_trainer_skips_artifacts():
    # train_gating.py exits 0 (not an error) when there isn't enough
    # validation/backtest data yet, and simply doesn't write artifacts -
    # aq must treat that as a no-op, not copy partial/missing files.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--gating-only"])

    with patch("aq_cli._run", run_mock), patch("pathlib.Path.exists", return_value=False), patch(
        "shutil.copy2"
    ) as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    copy_mock.assert_not_called()


def test_train_multitask_only_invokes_train_multitask_py_with_generated_version_id():
    # --multitask-only mirrors --gating-only exactly (see
    # aq_cli._train_multitask_only) - shells out to train_multitask.py
    # separately, tested on its own rather than via _parse_and_dispatch.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--multitask-only"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    argv = run_mock.call_args.args[0]
    assert argv[:2] == [sys.executable, "train_multitask.py"]
    assert argv[2:] == ["--version-id", "multitask-only-fixed-uuid"]
    assert copy_mock.call_count == 3


def test_train_multitask_only_passes_through_seed_and_ranking_objective():
    # V5.1 Phase 3 (item 1) - the `aq`-level entry point for the seed-
    # ensembling/ranking-objective-A/B workflow, previously only reachable
    # by calling train_multitask.py directly.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--multitask-only", "--seed", "43", "--ranking-objective", "listnet"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2"):
        exit_code = args.func(args)

    assert exit_code == 0
    argv = run_mock.call_args.args[0]
    assert argv[:2] == [sys.executable, "train_multitask.py"]
    assert argv[2:] == [
        "--version-id", "multitask-only-fixed-uuid",
        "--seed", "43",
        "--ranking-objective", "listnet",
    ]


def test_train_seed_and_ranking_objective_default_to_no_passthrough():
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--multitask-only"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2"):
        args.func(args)

    argv = run_mock.call_args.args[0]
    assert "--seed" not in argv
    assert "--ranking-objective" not in argv


def test_train_seed_without_multitask_or_sequence_only_is_refused(capsys):
    # #417: --seed/--ranking-objective only work with --multitask-only/--sequence-only; they used to be ignored with a warning,
    # now the run stops before doing anything.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--seed", "43"])

    with patch("aq_cli._run", run_mock):
        exit_code = args.func(args)

    assert exit_code == 2
    run_mock.assert_not_called()
    assert "--seed needs --multitask-only or --sequence-only" in capsys.readouterr().err


def test_train_sequence_only_passes_through_seed_and_ranking_objective():
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--sequence-only", "--seed", "44", "--ranking-objective", "soft_spearman"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2"):
        exit_code = args.func(args)

    assert exit_code == 0
    argv = run_mock.call_args.args[0]
    assert argv[:2] == [sys.executable, "train_sequence.py"]
    assert argv[2:] == [
        "--version-id", "sequence-only-fixed-uuid",
        "--seed", "44",
        "--ranking-objective", "soft_spearman",
    ]


def test_train_multitask_only_propagates_trainer_failure_without_copying():
    run_mock = MagicMock(return_value=1)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--multitask-only"])

    with patch("aq_cli._run", run_mock), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    copy_mock.assert_not_called()


def test_train_multitask_only_leaves_active_ml_unchanged_when_trainer_skips_artifacts():
    # train_multitask.py exits 0 (not an error) when there isn't enough
    # train/validation/backtest data yet, and simply doesn't write
    # artifacts - aq must treat that as a no-op, not copy partial files.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--multitask-only"])

    with patch("aq_cli._run", run_mock), patch("pathlib.Path.exists", return_value=False), patch(
        "shutil.copy2"
    ) as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    copy_mock.assert_not_called()


def test_train_sequence_only_invokes_train_sequence_py_with_generated_version_id():
    # --sequence-only mirrors --multitask-only/--gating-only exactly (see
    # aq_cli._train_sequence_only) - shells out to train_sequence.py
    # separately, tested on its own rather than via _parse_and_dispatch.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--sequence-only"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    argv = run_mock.call_args.args[0]
    assert argv[:2] == [sys.executable, "train_sequence.py"]
    assert argv[2:] == ["--version-id", "sequence-only-fixed-uuid"]
    assert copy_mock.call_count == 3


def test_train_sequence_only_propagates_trainer_failure_without_copying():
    run_mock = MagicMock(return_value=1)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--sequence-only"])

    with patch("aq_cli._run", run_mock), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    copy_mock.assert_not_called()


def test_train_sequence_only_leaves_active_ml_unchanged_when_trainer_skips_artifacts():
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--sequence-only"])

    with patch("aq_cli._run", run_mock), patch("pathlib.Path.exists", return_value=False), patch(
        "shutil.copy2"
    ) as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    copy_mock.assert_not_called()


def test_train_topology_only_invokes_train_topology_py_with_generated_version_id():
    # --topology-only mirrors --sequence-only/--multitask-only/--gating-only
    # exactly (see aq_cli._train_topology_only).
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--topology-only"])

    with patch("aq_cli._run", run_mock), patch("aq_cli.uuid.uuid4", return_value="fixed-uuid"), patch(
        "pathlib.Path.exists", return_value=True
    ), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    argv = run_mock.call_args.args[0]
    assert argv[:2] == [sys.executable, "train_topology.py"]
    assert argv[2:] == ["--version-id", "topology-only-fixed-uuid"]
    assert copy_mock.call_count == 3


def test_train_topology_only_propagates_trainer_failure_without_copying():
    run_mock = MagicMock(return_value=1)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--topology-only"])

    with patch("aq_cli._run", run_mock), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    copy_mock.assert_not_called()


def test_train_topology_only_leaves_active_ml_unchanged_when_trainer_skips_artifacts():
    # The realistic case on a fresh checkout: no Postgres / not enough
    # accumulated experience_events yet (drained by the experience-worker,
    # not the audit-worker - see #71's correction), so train_topology.py
    # exits 0 without writing any of the three artifacts (Problems.md #56).
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--topology-only"])

    with patch("aq_cli._run", run_mock), patch("pathlib.Path.exists", return_value=False), patch(
        "shutil.copy2"
    ) as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    copy_mock.assert_not_called()


def test_train_rl_sizing_only_skips_when_artifacts_absent():
    # development/Problems.md #71: train_rl_sizing.py exits 0 without
    # writing artifacts when the multitask model/dataset files are
    # missing, or fewer than min_training_rows usable rows exist -
    # identical "skip must never look like fail" contract as topology.
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--rl-sizing-only"])

    with patch("aq_cli._run", run_mock), patch("pathlib.Path.exists", return_value=False), patch(
        "shutil.copy2"
    ) as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    copy_mock.assert_not_called()


def test_train_rl_sizing_only_copies_artifacts_when_present(tmp_path):
    run_mock = MagicMock(return_value=0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--rl-sizing-only"])

    with patch("aq_cli._run", run_mock), patch("pathlib.Path.exists", return_value=True), patch(
        "shutil.copy2"
    ) as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 0
    assert copy_mock.call_count == 3  # rl_sizing_model/feature_schema/training_metrics


def test_train_rl_sizing_only_propagates_trainer_failure():
    run_mock = MagicMock(return_value=1)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["train", "--rl-sizing-only"])

    with patch("aq_cli._run", run_mock), patch("shutil.copy2") as copy_mock:
        exit_code = args.func(args)

    assert exit_code == 1
    copy_mock.assert_not_called()


def test_test_wraps_pytest_tests_dir_excluding_lean_backtest_by_default():
    # Deliberately NOT using _parse_and_dispatch: cmd_test funnels through
    # _run_captured, not _run - see this file's module docstring. Also mocks
    # the docs sync, which a full run triggers.
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    assert captured_mock.call_args.args[0] == [
        sys.executable, "-m", "pytest", "--color=yes", "--durations=15", f"--junitxml={aq_cli.ROOT_DIR / 'coverage-report' / 'junit-last.xml'}", "tests/",
        "-m", "not lean_backtest",
    ]


def test_test_lean_flag_includes_lean_backtest_marker_and_drops_exclusion():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--lean"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    cmd = captured_mock.call_args.args[0]
    assert "not lean_backtest" not in cmd
    assert "tests/" in cmd


def test_test_full_is_an_alias_for_lean():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--full"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    assert "not lean_backtest" not in captured_mock.call_args.args[0]


def test_test_parallel_flag_adds_xdist_args():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--parallel"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    cmd = captured_mock.call_args.args[0]
    assert "-n" in cmd
    assert cmd[cmd.index("-n") + 1] == "auto"


def test_test_cli_flag_restricts_to_cli_subsystem_files():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--cli"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    cmd = captured_mock.call_args.args[0]
    assert "tests/test_aq_cli.py" in cmd
    assert "tests/" not in cmd
    assert "tests/test_risk_controls.py" not in cmd


def test_test_audit_flag_restricts_to_audit_subsystem_files():
    # V4.9 follow-up: audit/ (test_hash_chain.py/test_audit_queue.py/
    # test_postgres_audit.py/test_audit_postgres_worker.py/
    # test_audit_status_export.py) had no _SUBSYSTEM_TEST_FILES bucket at
    # all despite `aq audit-log` existing - a real coverage gap, not just
    # a doc one, since `aq test --audit` previously matched no files.
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--audit"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    cmd = captured_mock.call_args.args[0]
    assert "tests/test_hash_chain.py" in cmd
    assert "tests/test_audit_queue.py" in cmd
    assert "tests/test_risk_controls.py" not in cmd


def test_subsystem_test_files_maps_every_real_test_file_to_exactly_one_bucket():
    # Regression guard for the exact drift this fixed: _SUBSYSTEM_TEST_FILES
    # is hand-maintained (not derived from the filesystem), so it silently
    # falls behind as new test files are added. Locks in "every real
    # tests/test_*.py file (except the deliberately-excluded
    # test_lean_backtest_ml_coverage.py, gated by marker not subsystem
    # flag) appears in exactly one bucket" so a future new test file
    # missing from every bucket fails CI instead of just quietly working
    # via the flag-less default run.

    real_files = {
        p.name for p in (aq_cli.ROOT_DIR / "tests").glob("test_*.py")
        if p.name != "test_lean_backtest_ml_coverage.py"
    }
    mapped_files: dict[str, list[str]] = {}
    for bucket, files in aq_cli._SUBSYSTEM_TEST_FILES.items():
        for f in files:
            mapped_files.setdefault(f, []).append(bucket)

    missing = real_files - mapped_files.keys()
    assert not missing, f"test files present on disk but in no _SUBSYSTEM_TEST_FILES bucket: {sorted(missing)}"

    stale = mapped_files.keys() - real_files
    assert not stale, f"_SUBSYSTEM_TEST_FILES references files no longer on disk: {sorted(stale)}"

    duplicated = {f: buckets for f, buckets in mapped_files.items() if len(buckets) > 1}
    assert not duplicated, f"test files listed in more than one bucket: {duplicated}"


def test_test_multiple_subsystem_flags_combine():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--cli", "--risk"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    cmd = captured_mock.call_args.args[0]
    assert "tests/test_aq_cli.py" in cmd
    assert "tests/test_risk_controls.py" in cmd


def test_test_subsystem_flag_plus_lean_appends_lean_backtest_file():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--cli", "--lean"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    cmd = captured_mock.call_args.args[0]
    assert "tests/test_lean_backtest_ml_coverage.py" in cmd
    assert "not lean_backtest" not in cmd


def test_test_filtered_run_never_syncs_the_docs():
    """A --cli-only (or any subsystem-filtered) run is a subset of the suite."""
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    sync_mock = MagicMock()
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--cli"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort", sync_mock):
        args.func(args)

    sync_mock.assert_not_called()


def test_test_default_unfiltered_run_syncs_the_docs_and_writes_no_badge(tmp_path):
    captured_mock = MagicMock(return_value=(0, "\x1b[32m5 passed\x1b[0m in 0.42s"))
    sync_mock = MagicMock()
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test"])
    with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort", sync_mock):
        args.func(args)

    sync_mock.assert_called_once_with()
    assert not hasattr(aq_cli, "_update_readme_test_badge"), "the test badge is CI's (V6.6.6)"


def test_test_run_with_nothing_passed_does_not_sync_the_docs():
    sync_mock = MagicMock()
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test"])
    with patch("aq_cli._run_captured", MagicMock(return_value=(1, "1 error in 0.1s"))), patch("aq_cli._sync_doc_facts_best_effort", sync_mock):
        assert args.func(args) == 1

    sync_mock.assert_not_called()


def test_test_never_calls_run_or_a_real_subprocess():
    """Regression guard: mocking only aq_cli._run must NOT let cmd_test fall
    through to a real subprocess call - that gap previously caused every
    full test-suite run to recursively spawn another full, real `pytest
    tests/` subprocess via this exact test."""
    run_mock = MagicMock(return_value=0)
    popen_mock = MagicMock()
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test"])
    with patch("aq_cli._run", run_mock), patch("aq_cli.subprocess.Popen", popen_mock), patch(
        "aq_cli._run_captured", MagicMock(return_value=(0, "1 passed"))
    ), patch("aq_cli._sync_doc_facts_best_effort"):
        args.func(args)

    run_mock.assert_not_called()
    popen_mock.assert_not_called()


def test_backtest_uses_project_lean_image_by_default():
    # The project image is built from the pinned official engine and carries
    # the Lean-only Redis dependency, avoiding the Windows host bind mount.
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image", return_value=True
    ), patch(
        "generate_backtest_report.update_readme_from_latest_backtest", return_value=False
    ):
        _parse_and_dispatch(["backtest"], run_mock)

    expected_prefix = (
        [sys.executable, str(aq_cli.ROOT_DIR / "scripts" / "run_lean_cli_windows.py")]
        if sys.platform == "win32"
        else ["lean"]
    )
    assert run_mock.call_args.args[0] == [
        *expected_prefix,
        "backtest",
        ".",
        "--image",
        aq_cli.LOCAL_LEAN_ENGINE_IMAGE,
    ]


def test_backtest_image_flag_overrides_the_pinned_default():
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image"
    ) as ensure_image, patch(
        "generate_backtest_report.update_readme_from_latest_backtest", return_value=False
    ):
        _parse_and_dispatch(["backtest", "--image", "quantconnect/lean:99999"], run_mock)

    ensure_image.assert_not_called()

    expected_prefix = (
        [sys.executable, str(aq_cli.ROOT_DIR / "scripts" / "run_lean_cli_windows.py")]
        if sys.platform == "win32"
        else ["lean"]
    )
    assert run_mock.call_args.args[0] == [
        *expected_prefix,
        "backtest",
        ".",
        "--image",
        "quantconnect/lean:99999",
    ]


def test_ensure_local_lean_engine_image_skips_build_when_cached():
    with patch(
        "aq_cli.subprocess.run", return_value=SimpleNamespace(returncode=0)
    ) as subprocess_mock, patch("aq_cli._run") as run_mock:
        assert aq_cli._ensure_local_lean_engine_image() is True

    subprocess_mock.assert_called_once_with(
        ["docker", "image", "inspect", aq_cli.LOCAL_LEAN_ENGINE_IMAGE],
        cwd=str(aq_cli.ROOT_DIR),
        stdout=aq_cli.subprocess.DEVNULL,
        stderr=aq_cli.subprocess.DEVNULL,
        check=False,
    )
    run_mock.assert_not_called()


def test_ensure_local_lean_engine_image_builds_from_pinned_base_when_missing():
    with patch(
        "aq_cli.subprocess.run", return_value=SimpleNamespace(returncode=1)
    ), patch("aq_cli._run", return_value=0) as run_mock:
        assert aq_cli._ensure_local_lean_engine_image() is True

    assert run_mock.call_args.args[0] == [
        "docker", "build", "--file", str(aq_cli.ROOT_DIR / "Dockerfile.lean"),
        "--tag", aq_cli.LOCAL_LEAN_ENGINE_IMAGE,
        "--build-arg", f"LEAN_BASE_IMAGE={aq_cli.PINNED_LEAN_ENGINE_IMAGE}",
        str(aq_cli.ROOT_DIR),
    ]


def test_backtest_updates_readme_on_success():
    run_mock = MagicMock(return_value=0)
    report_mock = MagicMock(return_value=True)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image", return_value=True
    ), patch(
        "generate_backtest_report.update_readme_from_latest_backtest", report_mock
    ):
        _parse_and_dispatch(["backtest"], run_mock)

    report_mock.assert_called_once()


def test_backtest_attempts_readme_update_even_when_lean_returns_nonzero():
    # A non-zero lean exit code must NOT skip the README update: on a
    # resource-constrained machine Lean's Python-shutdown teardown can time
    # out (a benign cosmetic error fired AFTER results are written) and
    # return non-zero even though the backtest fully completed. The update
    # function self-guards against picking an incomplete run, so it's always
    # safe to attempt - see development/Problems.md. The exit code is still
    # propagated to the caller.
    run_mock = MagicMock(return_value=1)
    report_mock = MagicMock(return_value=True)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image", return_value=True
    ), patch(
        "generate_backtest_report.update_readme_from_latest_backtest", report_mock
    ):
        exit_code = _parse_and_dispatch(["backtest"], run_mock)

    report_mock.assert_called_once()
    assert exit_code == 1


def test_backtest_never_fails_when_report_generation_raises():
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch(
        "aq_cli._ensure_local_lean_engine_image", return_value=True
    ), patch(
        "generate_backtest_report.update_readme_from_latest_backtest", side_effect=RuntimeError("boom")
    ):
        exit_code = _parse_and_dispatch(["backtest"], run_mock)

    assert exit_code == 0


def test_backtest_errors_cleanly_when_lean_not_found(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["backtest"])
    with patch("aq_cli._find_quantconnect_lean_binary", return_value=None):
        result = args.func(args)

    assert result == 1
    assert "not found" in capsys.readouterr().err


# --- profile --------------------------------------------------------------


def test_profile_wraps_profile_inference_script_with_defaults():
    # --iterations is deliberately NOT forwarded when the user didn't pass
    # it - profile_inference.py's own default (10000) and
    # profile_subsystems.py's own default (200, given
    # build_market_topology()'s real ~500ms/call cost) are different on
    # purpose; hardcoding either one here would silently override the
    # other whenever a --<subsystem> flag routes to the other script.
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile"], run_mock)

    assert run_mock.call_args.args[0] == [
        sys.executable, "scripts/profile_inference.py", "--sort", "cumulative",
    ]


def test_profile_forwards_iterations_and_sort():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--iterations", "500", "--sort", "tottime"], run_mock)

    assert run_mock.call_args.args[0] == [
        sys.executable, "scripts/profile_inference.py", "--iterations", "500", "--sort", "tottime",
    ]


def test_profile_forwards_batched_flag_only_when_set():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--batched"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--batched" in cmd


def test_profile_omits_batched_flag_by_default():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--batched" not in cmd


def test_profile_returns_the_underlying_exit_code():
    run_mock = MagicMock(return_value=3)
    exit_code = _parse_and_dispatch(["profile"], run_mock)

    assert exit_code == 3


def test_profile_subsystem_flag_routes_to_profile_subsystems_script():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--liquidity"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert cmd[0:2] == [sys.executable, "scripts/profile_subsystems.py"]
    assert "--liquidity" in cmd


def test_profile_multiple_subsystem_flags_all_forwarded():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--regime", "--gating"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert cmd[0:2] == [sys.executable, "scripts/profile_subsystems.py"]
    assert "--regime" in cmd
    assert "--gating" in cmd


def test_profile_subsystem_flag_forwards_explicit_iterations():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--topology", "--iterations", "50"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--iterations" in cmd
    assert cmd[cmd.index("--iterations") + 1] == "50"


def test_profile_subsystem_flag_omits_iterations_when_not_given():
    # Lets profile_subsystems.py's own lower default (200, not
    # profile_inference.py's 10000) apply.
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--indicators"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--iterations" not in cmd


def test_profile_learned_topology_flag_uses_hyphenated_cli_form():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--learned-topology"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--learned-topology" in cmd


def test_profile_topology_cached_flag_uses_hyphenated_cli_form():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--topology-cached"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--topology-cached" in cmd


def test_profile_batched_with_subsystem_flag_errors_and_does_not_run(capsys):
    run_mock = MagicMock(return_value=0)
    exit_code = _parse_and_dispatch(["profile", "--liquidity", "--batched"], run_mock)

    assert exit_code == 1
    assert "--batched" in capsys.readouterr().err
    run_mock.assert_not_called()


def test_profile_forwards_no_gc_flag_only_when_set():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--no-gc"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--no-gc" in cmd


def test_profile_forwards_bucket_report_flag_only_when_set():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--bucket-report"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--bucket-report" in cmd


def test_profile_omits_no_gc_and_bucket_report_by_default():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--no-gc" not in cmd
    assert "--bucket-report" not in cmd


def test_profile_no_gc_with_subsystem_flag_errors_and_does_not_run(capsys):
    run_mock = MagicMock(return_value=0)
    exit_code = _parse_and_dispatch(["profile", "--liquidity", "--no-gc"], run_mock)

    assert exit_code == 1
    assert "--no-gc" in capsys.readouterr().err
    run_mock.assert_not_called()


def test_profile_options_flag_routes_to_profile_subsystems_script():
    # V4.9 Priority 7
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--options"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert cmd[0:2] == [sys.executable, "scripts/profile_subsystems.py"]
    assert "--options" in cmd


def test_profile_forwards_parallel_flag_only_when_set():
    # V4.9 Priority 6
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--parallel"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert cmd[0:2] == [sys.executable, "scripts/profile_inference.py"]
    assert "--parallel" in cmd


def test_profile_omits_parallel_flag_by_default():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--parallel" not in cmd


def test_profile_forwards_pool_workers_and_symbols_per_bar_only_when_given():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--parallel", "--pool-workers", "8", "--symbols-per-bar", "20"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert cmd[cmd.index("--pool-workers") + 1] == "8"
    assert cmd[cmd.index("--symbols-per-bar") + 1] == "20"


def test_profile_omits_pool_workers_and_symbols_per_bar_when_not_given():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["profile", "--parallel"], run_mock)

    cmd = run_mock.call_args.args[0]
    assert "--pool-workers" not in cmd
    assert "--symbols-per-bar" not in cmd


def test_profile_parallel_with_subsystem_flag_errors_and_does_not_run(capsys):
    run_mock = MagicMock(return_value=0)
    exit_code = _parse_and_dispatch(["profile", "--liquidity", "--parallel"], run_mock)

    assert exit_code == 1
    assert "--parallel" in capsys.readouterr().err
    run_mock.assert_not_called()


def test_report_builds_expected_lean_report_command():
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"):
        _parse_and_dispatch(["report", "2026-07-04_13-06-51", "1366365999"], run_mock)

    argv = run_mock.call_args.args[0]
    assert argv[0:2] == ["lean", "report"]
    assert "--backtest-results" in argv
    assert str(argv[argv.index("--backtest-results") + 1]).endswith("1366365999.json")
    assert "--overwrite" in argv


def test_api_wraps_uvicorn_on_port_8001():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["api"], run_mock)

    argv = run_mock.call_args.args[0]
    assert argv == [sys.executable, "-m", "uvicorn", "monitoring.api_server:app", "--host", "127.0.0.1", "--port", "8001", "--reload"]


def test_webui_runs_npm_run_dev_in_webui_dir():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["webui"], run_mock)

    args, _kwargs = run_mock.call_args
    assert args[0][-5:] == ["run", "dev", "--", "--port", "8080"]


def test_docker_up_default_starts_redis_and_postgres():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["docker", "up"], run_mock)

    assert run_mock.call_args.args[0] == ["docker", "compose", "up", "-d", "redis", "postgres"]


def test_docker_up_lean_uses_profile():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["docker", "up", "--lean"], run_mock)

    assert run_mock.call_args.args[0] == ["docker", "compose", "--profile", "lean", "up", "-d"]


def test_docker_up_all_includes_every_worker():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["docker", "up", "--all"], run_mock)

    argv = run_mock.call_args.args[0]
    # "engine" is the one consolidated aether-quant-engine build (app +
    # every worker) - see docker-compose.yml's `engine` service.
    for service in ("redis", "postgres", "engine", "experience-worker", "audit-worker", "performance-trigger-worker", "retraining-worker", "telegram-worker"):
        assert service in argv


def test_docker_build_wraps_compose_build():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["docker", "build"], run_mock)

    assert run_mock.call_args.args[0] == ["docker", "compose", "build", "engine"]


def test_paper_readiness_wraps_the_report_module():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["paper-readiness"], run_mock)

    assert run_mock.call_args.args[0] == [sys.executable, "-m", "execution.paper_readiness_report"]


def test_retrain_dispatches_stage_and_forwards_extra_args():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["retrain", "promote", "--version-id", "abc-123"], run_mock)

    assert run_mock.call_args.args[0] == [
        sys.executable,
        "-m",
        "retraining.orchestrator",
        "promote",
        "--version-id",
        "abc-123",
    ]


def test_retrain_rejects_unknown_stage():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["retrain", "not_a_real_stage"])
        raise AssertionError("expected SystemExit for an invalid stage choice")
    except SystemExit:
        pass


def test_status_git_wraps_git_status(monkeypatch):
    import aq_devtools

    calls = []
    monkeypatch.setattr(aq_devtools, "RUN", lambda command, **kwargs: calls.append(command) or MagicMock(returncode=0))
    args = aq_cli.build_parser().parse_args(["status", "--git"])
    assert args.func(args) == 0 and calls == [["git", "status"]]


def test_trade_lock_on_writes_true(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["trade-lock", "--on"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    from risk.manual_override import read_manual_trade_lock_override

    assert read_manual_trade_lock_override(config_path) is True


def test_trade_lock_off_writes_false(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {"manual_trade_lock_override": true}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["trade-lock", "--off", "--yes"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    from risk.manual_override import read_manual_trade_lock_override

    assert read_manual_trade_lock_override(config_path) is False


def test_trade_lock_auto_clears_override(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {"manual_trade_lock_override": true}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["trade-lock", "--auto", "--yes"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    from risk.manual_override import read_manual_trade_lock_override

    assert read_manual_trade_lock_override(config_path) is None


def test_trade_lock_status_prints_current_state(tmp_path, capsys):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {"manual_trade_lock_override": false}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["trade-lock", "--status"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    assert "OFF" in capsys.readouterr().out


def test_trade_lock_requires_exactly_one_flag():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["trade-lock"])
        raise AssertionError("expected SystemExit when no trade-lock flag is given")
    except SystemExit:
        pass


# --- `aq kill-switch` (V5.1 Phase 6) ---


def test_kill_switch_arm_writes_true(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["kill-switch", "--arm"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    from risk.manual_override import read_kill_switch_manual_override

    assert read_kill_switch_manual_override(config_path) is True


def test_kill_switch_disarm_writes_false(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {"kill_switch_manual_override": true}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["kill-switch", "--disarm", "--yes"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    from risk.manual_override import read_kill_switch_manual_override

    assert read_kill_switch_manual_override(config_path) is False


def test_kill_switch_auto_clears_override(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {"kill_switch_manual_override": true}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["kill-switch", "--auto", "--yes"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    from risk.manual_override import read_kill_switch_manual_override

    assert read_kill_switch_manual_override(config_path) is None


def test_kill_switch_status_prints_current_state(tmp_path, capsys):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"phase_v2": {"risk": {"kill_switch_manual_override": false}}}', encoding="utf-8")

    parser = aq_cli.build_parser()
    args = parser.parse_args(["kill-switch", "--status"])
    with patch("aq_cli.CONFIG_PATH", config_path):
        args.func(args)

    assert "DISARMED" in capsys.readouterr().out


def test_kill_switch_requires_exactly_one_flag():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["kill-switch"])
        raise AssertionError("expected SystemExit when no kill-switch flag is given")
    except SystemExit:
        pass


def test_kill_switch_history_errors_without_postgres_dsn(monkeypatch, capsys):
    monkeypatch.delenv("AETHER_POSTGRES_DSN", raising=False)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["kill-switch", "--history"])

    exit_code = args.func(args)
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "AETHER_POSTGRES_DSN" in captured.err


def test_kill_switch_history_filters_to_kill_switch_trips(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    conn_mock = MagicMock()
    fake_rows = [
        {"created_at": "2026-07-17T12:00:00Z", "event_type": "live_mode_transition", "payload": {"event": "kill_switch_tripped", "triggers": ["rolling_sharpe_below_floor"]}},
        {"created_at": "2026-07-17T12:05:00Z", "event_type": "live_mode_transition", "payload": {"event": "some_other_transition"}},
    ]
    with patch("psycopg.connect", return_value=conn_mock), \
         patch("audit.fetch_recent_events", return_value=fake_rows):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["kill-switch", "--history"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "kill_switch_tripped" in captured.out
    assert "some_other_transition" not in captured.out
    conn_mock.close.assert_called_once()


def test_kill_switch_history_reports_no_trips(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    conn_mock = MagicMock()
    with patch("psycopg.connect", return_value=conn_mock), \
         patch("audit.fetch_recent_events", return_value=[]):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["kill-switch", "--history"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "no kill-switch trips" in captured.out.lower()


def test_kill_switch_history_connection_failure_returns_error(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    with patch("psycopg.connect", side_effect=Exception("connection refused")):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["kill-switch", "--history"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "connection refused" in captured.err


# --- `aq retrain auto-rollback` (V5.1 Phase 6) ---


def test_retrain_auto_rollback_dispatches_to_orchestrator():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["retrain", "auto-rollback", "--status"], run_mock)

    assert run_mock.call_args.args[0] == [sys.executable, "-m", "retraining.orchestrator", "auto-rollback", "--status"]


def test_retrain_auto_rollback_dry_run_dispatches_to_orchestrator():
    run_mock = MagicMock(return_value=0)
    _parse_and_dispatch(["retrain", "auto-rollback", "--dry-run"], run_mock)

    assert run_mock.call_args.args[0] == [sys.executable, "-m", "retraining.orchestrator", "auto-rollback", "--dry-run"]


# --- fetch ------------------------------------------------------------------


def _sample_fetch_report(**overrides) -> dict:
    report = {
        "ticker": "DOGEUSD",
        "asset_class": "crypto",
        "yahoo_symbol": "DOGE-USD",
        "data_path": "/tmp/dogeusd_trade.zip",
        "action": "dry_run",
        "rows_fetched": 3,
        "suggested_available_from": "2023-01-01",
        "suggested_available_to": "2023-01-03",
        "config_status": "not_attempted",
    }
    report.update(overrides)
    return report


def test_fetch_dispatches_to_fetch_adhoc_asset_with_parsed_args():
    fetch_mock = MagicMock(return_value=_sample_fetch_report())
    parser = aq_cli.build_parser()
    args = parser.parse_args(["fetch", "crypto", "--ticker", "DOGEUSD", "--start", "2023-01-01", "--end", "2023-01-03"])
    with patch("aq_cli.fetch_adhoc_asset", fetch_mock):
        exit_code = args.func(args)

    fetch_mock.assert_called_once_with("crypto", "DOGEUSD", "2023-01-01", "2023-01-03", apply=False, extra_metadata=None)
    assert exit_code == 0


def test_fetch_apply_flag_is_forwarded():
    fetch_mock = MagicMock(return_value=_sample_fetch_report(action="written", config_status="added"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "crypto", "--ticker", "DOGEUSD", "--start", "2023-01-01", "--end", "2023-01-03", "--apply"]
    )
    with patch("aq_cli.fetch_adhoc_asset", fetch_mock):
        args.func(args)

    fetch_mock.assert_called_once_with("crypto", "DOGEUSD", "2023-01-01", "2023-01-03", apply=True, extra_metadata=None)


def test_fetch_rejects_unsupported_asset_class():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["fetch", "derivative", "--ticker", "X", "--start", "2020-01-01", "--end", "2020-02-01"])
        raise AssertionError("expected SystemExit - 'derivative' not supported until V3")
    except SystemExit:
        pass


def test_fetch_rejects_non_iso_dates():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["fetch", "stock", "--ticker", "AAPL", "--start", "02.02.2017", "--end", "2018-01-01"])
        raise AssertionError("expected SystemExit for a non-ISO-8601 date")
    except SystemExit:
        pass


def test_fetch_returns_nonzero_when_no_data_returned():
    fetch_mock = MagicMock(return_value=_sample_fetch_report(action="no_data_returned", rows_fetched=0))
    parser = aq_cli.build_parser()
    args = parser.parse_args(["fetch", "stock", "--ticker", "X", "--start", "2020-01-01", "--end", "2020-02-01"])
    with patch("aq_cli.fetch_adhoc_asset", fetch_mock):
        assert args.func(args) == 1


def test_fetch_prints_added_config_status(capsys):
    fetch_mock = MagicMock(return_value=_sample_fetch_report(action="written", config_status="added"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "crypto", "--ticker", "DOGEUSD", "--start", "2023-01-01", "--end", "2023-01-03", "--apply"]
    )
    with patch("aq_cli.fetch_adhoc_asset", fetch_mock):
        args.func(args)

    out = capsys.readouterr().out
    assert "added a new DOGEUSD asset block" in out
    assert "Ready to prepare training" in out


def test_fetch_prints_already_exists_config_status(capsys):
    fetch_mock = MagicMock(return_value=_sample_fetch_report(action="written", config_status="already_exists"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "crypto", "--ticker", "DOGEUSD", "--start", "2023-01-01", "--end", "2023-01-03", "--apply"]
    )
    with patch("aq_cli.fetch_adhoc_asset", fetch_mock):
        args.func(args)

    assert "already configured" in capsys.readouterr().out


# --- fetch futures/options (IB-backed) ---------------------------------------


def test_fetch_futures_accepts_new_asset_class():
    parser = aq_cli.build_parser()
    args = parser.parse_args(["fetch", "futures", "--ticker", "ES", "--start", "2020-01-01", "--end", "2020-02-01", "--expiry", "2020-06-19"])
    assert args.asset_class == "futures"


def test_fetch_options_accepts_strike_and_right():
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "options", "--ticker", "SPY", "--start", "2020-01-01", "--end", "2020-02-01",
         "--expiry", "2020-06-19", "--strike", "300", "--right", "call"]
    )
    assert args.strike == 300.0
    assert args.right == "call"


def test_fetch_futures_requires_expiry():
    parser = aq_cli.build_parser()
    args = parser.parse_args(["fetch", "futures", "--ticker", "ES", "--start", "2020-01-01", "--end", "2020-02-01"])
    exit_code = args.func(args)
    assert exit_code == 1


def test_fetch_options_requires_strike_and_right():
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "options", "--ticker", "SPY", "--start", "2020-01-01", "--end", "2020-02-01", "--expiry", "2020-06-19"]
    )
    exit_code = args.func(args)
    assert exit_code == 1


def test_fetch_futures_fails_cleanly_when_ib_not_configured(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "futures", "--ticker", "ES", "--start", "2020-01-01", "--end", "2020-02-01", "--expiry", "2020-06-19"]
    )
    with patch("aq_cli.connect_ib", side_effect=aq_cli.IBNotConfiguredError("IB is not configured: ...")):
        exit_code = args.func(args)

    assert exit_code == 1
    assert "IB is not configured" in capsys.readouterr().err


def test_fetch_futures_connects_and_disconnects_ib_around_fetch():
    fake_ib = MagicMock()
    fetch_mock = MagicMock(return_value=_sample_fetch_report(asset_class="futures", ticker="ES"))
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "futures", "--ticker", "ES", "--start", "2020-01-01", "--end", "2020-02-01", "--expiry", "2020-06-19"]
    )
    with patch("aq_cli.connect_ib", return_value=fake_ib), patch("aq_cli.disconnect_ib") as disconnect_mock, patch(
        "aq_cli.fetch_adhoc_asset", fetch_mock
    ):
        args.func(args)

    disconnect_mock.assert_called_once_with(fake_ib)
    fetch_mock.assert_called_once()
    assert fetch_mock.call_args.kwargs["fetch_fn"] is not None


def test_fetch_futures_disconnects_ib_even_if_fetch_raises():
    fake_ib = MagicMock()
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["fetch", "futures", "--ticker", "ES", "--start", "2020-01-01", "--end", "2020-02-01", "--expiry", "2020-06-19"]
    )
    with patch("aq_cli.connect_ib", return_value=fake_ib), patch("aq_cli.disconnect_ib") as disconnect_mock, patch(
        "aq_cli.fetch_adhoc_asset", side_effect=RuntimeError("boom")
    ):
        try:
            args.func(args)
            raise AssertionError("expected RuntimeError to propagate")
        except RuntimeError:
            pass

    disconnect_mock.assert_called_once_with(fake_ib)


# --- ib status ----------------------------------------------------------------


def test_ib_status_disabled(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["ib", "status"])
    with patch("aq_cli.ib_readiness_status", return_value="disabled"):
        exit_code = args.func(args)

    assert exit_code == 0
    assert "disabled" in capsys.readouterr().out


def test_ib_status_credentials_missing(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["ib", "status"])
    with patch("aq_cli.ib_readiness_status", return_value="enabled_but_lean_credentials_missing"):
        exit_code = args.func(args)

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "aq secrets set IB_ACCOUNT" in out and "aq render-lean-config" in out


def test_ib_status_reachable(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["ib", "status"])
    with patch("aq_cli.ib_readiness_status", return_value="ready"), patch(
        "aq_cli.attempt_connection", return_value=(True, "reachable")
    ):
        exit_code = args.func(args)

    assert exit_code == 0
    assert "reachable" in capsys.readouterr().out


def test_ib_status_not_reachable(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["ib", "status"])
    with patch("aq_cli.ib_readiness_status", return_value="ready"), patch(
        "aq_cli.attempt_connection", return_value=(False, "connection failed — timeout")
    ):
        exit_code = args.func(args)

    out = capsys.readouterr().out
    assert exit_code == 1
    assert "not reachable" in out


# --- assets status ------------------------------------------------------------


def test_assets_status_reports_all_sections(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["assets", "status"])
    with patch("monitoring.assets_status.ib_readiness_status", return_value="disabled"), patch(
        "monitoring.assets_status.load_futures_contract_specs", return_value={"ES": {}, "NQ": {}}
    ), patch(
        "monitoring.assets_status.load_cached_fred_series",
        return_value={"treasury_10yr": [{"date": date(2026, 7, 1), "value": 0.04}]},
    ):
        exit_code = args.func(args)

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "IB: disabled" in out
    assert "futures_risk.enabled: False" in out
    assert "options_risk.enabled: False" in out
    assert "Futures contract specs loaded: 2" in out
    assert "FRED cache: 1 series populated" in out
    assert "2026-07-01" in out
    assert "Configured futures assets: 0" in out
    assert "Configured options assets: 0" in out


def test_assets_status_empty_fred_cache_reports_never_populated(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["assets", "status"])
    with patch("monitoring.assets_status.ib_readiness_status", return_value="disabled"), patch(
        "monitoring.assets_status.load_futures_contract_specs", return_value={}
    ), patch("monitoring.assets_status.load_cached_fred_series", return_value={}):
        args.func(args)

    assert "never populated" in capsys.readouterr().out


def test_assets_status_counts_configured_futures_and_options_assets(tmp_path, capsys, monkeypatch):
    config = {
        "phase_v2": {"futures_risk": {"enabled": True}, "options_risk": {"enabled": False}},
        "phase1": {
            "universe": {
                "assets": [
                    {"ticker": "ES", "asset_class": "future"},
                    {"ticker": "SPY_500C", "asset_class": "option"},
                    {"ticker": "SPY_490P", "asset_class": "option"},
                    {"ticker": "AAPL", "security_type": "equity"},
                ]
            }
        },
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    lean_path = tmp_path / "lean.json"
    lean_path.write_text(json.dumps({"ib-account": "", "ib-user-name": ""}), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "LEAN_JSON_PATH", lean_path)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["assets", "status"])
    with patch("monitoring.assets_status.load_futures_contract_specs", return_value={}), patch(
        "monitoring.assets_status.load_cached_fred_series", return_value={}
    ):
        args.func(args)

    out = capsys.readouterr().out
    assert "futures_risk.enabled: True" in out
    assert "options_risk.enabled: False" in out
    assert "Configured futures assets: 1" in out
    assert "Configured options assets: 2" in out


# --- update-check ---------------------------------------------------------


def test_parse_simple_version_accepts_clean_dotted_integers():
    assert aq_cli._parse_simple_version("1.2.3") == (1, 2, 3)
    assert aq_cli._parse_simple_version("0.1.0") == (0, 1, 0)


def test_parse_simple_version_rejects_dev_and_local_builds():
    # setuptools-scm's fallback for untagged installs - must never be
    # compared as if it were a real release, or every dev build would look
    # "outdated" forever.
    assert aq_cli._parse_simple_version("0.1.dev35+gc744f9ca4.d20260704") is None
    assert aq_cli._parse_simple_version("") is None


def test_update_cache_round_trips(tmp_path):
    cache_path = tmp_path / "update_check.json"
    with patch("aq_cli.UPDATE_CACHE_PATH", cache_path):
        aq_cli._write_update_cache("9.9.9")
        cache = aq_cli._read_update_cache()

    assert cache["latest_version"] == "9.9.9"
    assert "last_checked" in cache


def test_read_update_cache_returns_empty_dict_when_missing(tmp_path):
    with patch("aq_cli.UPDATE_CACHE_PATH", tmp_path / "does_not_exist.json"):
        assert aq_cli._read_update_cache() == {}


def test_check_for_update_prints_notice_when_outdated(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("AQ_SKIP_UPDATE_CHECK", raising=False)  # a shell that sets it would otherwise fail this test
    with patch("aq_cli.UPDATE_CACHE_PATH", tmp_path / "update_check.json"), patch(
        "aq_cli.installed_version", return_value="1.0.0"
    ), patch("aq_cli._fetch_latest_version_from_pypi", return_value="2.0.0"):
        aq_cli.check_for_update()

    err = capsys.readouterr().err
    assert "2.0.0" in err
    assert "1.0.0" in err
    assert "pip install --upgrade aether-quant" in err


def test_check_for_update_silent_when_up_to_date(tmp_path, capsys):
    with patch("aq_cli.UPDATE_CACHE_PATH", tmp_path / "update_check.json"), patch(
        "aq_cli.installed_version", return_value="2.0.0"
    ), patch("aq_cli._fetch_latest_version_from_pypi", return_value="2.0.0"):
        aq_cli.check_for_update()

    assert capsys.readouterr().err == ""


def test_check_for_update_silent_on_dev_build(tmp_path, capsys):
    with patch("aq_cli.UPDATE_CACHE_PATH", tmp_path / "update_check.json"), patch(
        "aq_cli.installed_version", return_value="0.1.dev35+gc744f9ca4.d20260704"
    ), patch("aq_cli._fetch_latest_version_from_pypi", return_value="2.0.0"):
        aq_cli.check_for_update()

    assert capsys.readouterr().err == ""


def test_check_for_update_never_raises_when_pypi_unreachable(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("AQ_SKIP_UPDATE_CHECK", raising=False)  # a shell that sets it would skip the branch under test (and its coverage)
    with patch("aq_cli.UPDATE_CACHE_PATH", tmp_path / "update_check.json"), patch(
        "aq_cli.installed_version", return_value="1.0.0"
    ), patch("aq_cli._fetch_latest_version_from_pypi", side_effect=Exception("network down")):
        aq_cli.check_for_update()  # must not raise

    assert capsys.readouterr().err == ""


def test_check_for_update_respects_skip_env_var(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AQ_SKIP_UPDATE_CHECK", "1")
    fetch_mock = MagicMock(return_value="2.0.0")
    with patch("aq_cli.UPDATE_CACHE_PATH", tmp_path / "update_check.json"), patch(
        "aq_cli.installed_version", return_value="1.0.0"
    ), patch("aq_cli._fetch_latest_version_from_pypi", fetch_mock):
        aq_cli.check_for_update()

    fetch_mock.assert_not_called()
    assert capsys.readouterr().err == ""


def test_check_for_update_uses_cache_within_interval(tmp_path):
    cache_path = tmp_path / "update_check.json"
    with patch("aq_cli.UPDATE_CACHE_PATH", cache_path):
        aq_cli._write_update_cache("1.5.0")
        fetch_mock = MagicMock(return_value="9.9.9")
        with patch("aq_cli._fetch_latest_version_from_pypi", fetch_mock):
            latest = aq_cli._latest_known_version()

    fetch_mock.assert_not_called()
    assert latest == "1.5.0"


# ---------------------------------------------------------------------------
# aq config
# ---------------------------------------------------------------------------


def _config_fixture(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "phase_v2": {
                    "gating_network": {"baseline_weight": 0.25, "learned_model_enabled": True},
                    "retraining": {"eligible_severities": ["warning", "critical"]},
                    "liquidity": {"fill_slippage": {"source": "round_trip", "max_bps": 500.0}},
                    "limit_orders": {
                        "enabled": False,
                        "asset_classes": ["equity", "crypto", "bond", "future", "option"],
                        "fallback_to_market_on_timeout": {"equity": True, "future": False},
                    },
                    "topology": {"cache_enabled": False, "correlation_stability_tolerance": 0.02},
                    "gc_tuning": {"freeze_after_load_enabled": False},
                    "inference_parallelism": {"enabled": False},
                    # V5.1 Phase 1 - reuses already-fixtured keys as preset
                    # override targets rather than inventing new ones.
                    "presets": {
                        "active": "moderate",
                        "moderate": {"phase_v2.gating_network.baseline_weight": 0.5},
                        "aggressive": {
                            "phase_v2.gating_network.baseline_weight": 0.75,
                            "phase_v2.topology.cache_enabled": True,
                        },
                    },
                }
            },
            indent=4,
        )
        + "\n",
        encoding="utf-8",
    )
    return config_path


def _run_config(config_path, argv, capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["config", *argv])
    with patch("aq_cli.CONFIG_PATH", config_path):
        exit_code = args.func(args)
    return exit_code, capsys.readouterr()


def test_config_bare_dumps_entire_file(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, [], capsys)

    assert exit_code == 0
    assert json.loads(captured.out) == json.loads(config_path.read_text(encoding="utf-8"))


def test_config_get_existing_nested_scalar(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.gating_network.baseline_weight"], capsys)

    assert exit_code == 0
    assert captured.out.strip() == "0.25"


def test_config_get_nested_dict_returns_json(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.gating_network"], capsys)

    assert exit_code == 0
    assert json.loads(captured.out) == {"baseline_weight": 0.25, "learned_model_enabled": True}


def test_config_get_missing_key_errors(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.does_not_exist"], capsys)

    assert exit_code == 1
    assert "no such config key" in captured.err


def test_config_set_flips_bool_and_round_trips(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.gating_network.learned_model_enabled", "false"], capsys
    )
    assert exit_code == 0
    assert "True -> False" in captured.out

    _, captured = _run_config(config_path, ["get", "phase_v2.gating_network.learned_model_enabled"], capsys)
    assert captured.out.strip() == "false"


def test_config_set_list_with_json_array(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, _ = _run_config(
        config_path, ["set", "phase_v2.retraining.eligible_severities", '["critical"]'], capsys
    )

    assert exit_code == 0
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["retraining"]["eligible_severities"] == ["critical"]


def test_config_set_non_json_bare_word_falls_back_to_string(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, _ = _run_config(config_path, ["set", "phase_v2.gating_network.baseline_weight", "learned", "--force"], capsys)

    assert exit_code == 0
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["gating_network"]["baseline_weight"] == "learned"


def test_config_set_missing_key_errors_and_leaves_file_untouched(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)
    original = config_path.read_text(encoding="utf-8")

    exit_code, captured = _run_config(config_path, ["set", "phase_v2.does_not_exist", "1"], capsys)

    assert exit_code == 1
    assert "no such config key" in captured.err
    assert config_path.read_text(encoding="utf-8") == original


def test_config_set_writes_backup_matching_pre_set_content(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)
    original = config_path.read_text(encoding="utf-8")

    _run_config(config_path, ["set", "phase_v2.gating_network.baseline_weight", "0.5"], capsys)

    backup_path = config_path.with_suffix(".json.bak")
    assert backup_path.exists()
    assert backup_path.read_text(encoding="utf-8") == original


def test_config_set_type_change_is_refused_without_force_and_warned_with_it(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)
    original = config_path.read_text(encoding="utf-8")

    exit_code, captured = _run_config(config_path, ["set", "phase_v2.gating_network.baseline_weight", "hello"], capsys)
    assert exit_code == 1 and "would change type from float to str" in captured.err and "--force" in captured.err
    assert config_path.read_text(encoding="utf-8") == original

    exit_code, captured = _run_config(config_path, ["set", "phase_v2.gating_network.baseline_weight", "hello", "--force"], capsys)
    assert exit_code == 0
    assert "WARNING: type changed from float to str" in captured.err


def test_config_set_inference_parallelism_enabled_true_warns_about_windows_slowdown(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.inference_parallelism.enabled", "true"], capsys
    )

    assert exit_code == 0
    assert "Problems.md #65" in captured.err
    assert "Windows" in captured.err


def test_config_set_inference_parallelism_enabled_false_does_not_warn(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)
    # Fixture already has enabled=False; explicitly re-set to false (a no-op
    # value-wise) to confirm the warning is gated on the NEW value being
    # truthy, not merely on touching this dotted path at all.
    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.inference_parallelism.enabled", "false"], capsys
    )

    assert exit_code == 0
    assert "Problems.md #65" not in captured.err


def test_config_set_other_key_does_not_warn_about_inference_parallelism(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.gating_network.learned_model_enabled", "false"], capsys
    )

    assert exit_code == 0
    assert "Problems.md #65" not in captured.err


def test_config_get_fill_slippage_source_and_max_bps(tmp_path, capsys):
    """execution/risk realism follow-up: phase_v2.liquidity.fill_slippage.{source,max_bps}
    are reachable via the existing generic `aq config get` - no new CLI
    code needed, since main.py reads these via the same dotted-path
    config.json structure as every other phase_v2.* flag."""
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.liquidity.fill_slippage.source"], capsys)
    assert exit_code == 0
    assert captured.out.strip() == "round_trip"

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.liquidity.fill_slippage.max_bps"], capsys)
    assert exit_code == 0
    assert captured.out.strip() == "500.0"


def test_config_set_fill_slippage_source_to_impact_only(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.liquidity.fill_slippage.source", "impact_only"], capsys
    )

    assert exit_code == 0
    assert "'round_trip' -> 'impact_only'" in captured.out
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["liquidity"]["fill_slippage"]["source"] == "impact_only"


def test_config_set_fill_slippage_max_bps_to_custom_ceiling(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.liquidity.fill_slippage.max_bps", "100.0"], capsys
    )

    assert exit_code == 0
    assert "500.0 -> 100.0" in captured.out
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["liquidity"]["fill_slippage"]["max_bps"] == 100.0


def test_config_get_limit_orders_enabled(tmp_path, capsys):
    """Real limit-order support: phase_v2.limit_orders.enabled is
    reachable via the existing generic `aq config get` - no new CLI code
    needed, same pattern as fill_slippage above."""
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.limit_orders.enabled"], capsys)

    assert exit_code == 0
    assert captured.out.strip() == "false"


def test_config_set_limit_orders_enabled(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["set", "phase_v2.limit_orders.enabled", "true"], capsys)

    assert exit_code == 0
    assert "False -> True" in captured.out
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["limit_orders"]["enabled"] is True


def test_config_get_topology_cache_enabled(tmp_path, capsys):
    """development/Problems.md#36: phase_v2.topology.cache_enabled and
    .correlation_stability_tolerance are reachable via the existing
    generic `aq config get` - no new CLI code needed, same pattern as
    limit_orders above."""
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.topology.cache_enabled"], capsys)
    assert exit_code == 0
    assert captured.out.strip() == "false"

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.topology.correlation_stability_tolerance"], capsys)
    assert exit_code == 0
    assert captured.out.strip() == "0.02"


def test_config_set_topology_cache_enabled(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["set", "phase_v2.topology.cache_enabled", "true"], capsys)

    assert exit_code == 0
    assert "False -> True" in captured.out
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["topology"]["cache_enabled"] is True


def test_config_get_gc_tuning_freeze_after_load_enabled(tmp_path, capsys):
    """development/Problems.md#37: phase_v2.gc_tuning.freeze_after_load_enabled
    is reachable via the existing generic `aq config get` - no new CLI
    code needed, same pattern as limit_orders above."""
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.gc_tuning.freeze_after_load_enabled"], capsys)

    assert exit_code == 0
    assert captured.out.strip() == "false"


def test_config_set_gc_tuning_freeze_after_load_enabled(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.gc_tuning.freeze_after_load_enabled", "true"], capsys
    )

    assert exit_code == 0
    assert "False -> True" in captured.out
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["gc_tuning"]["freeze_after_load_enabled"] is True


def test_config_get_limit_orders_asset_classes_list(tmp_path, capsys):
    """asset_classes is a JSON list, not a scalar - confirms the generic
    dotted-path tool round-trips list-typed config values too, a shape
    fill_slippage's all-scalar fields never exercised."""
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["get", "phase_v2.limit_orders.asset_classes"], capsys)

    assert exit_code == 0
    assert json.loads(captured.out) == ["equity", "crypto", "bond", "future", "option"]


def test_config_set_limit_orders_fallback_to_market_per_asset_class(tmp_path, capsys):
    """fallback_to_market_on_timeout is a per-asset-class dict, not a
    single global bool - confirms a single key WITHIN that nested dict is
    independently gettable/settable through the existing generic tool,
    proving the per-asset-class override shape works with no new CLI
    code, same as everything else in this feature."""
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(
        config_path, ["get", "phase_v2.limit_orders.fallback_to_market_on_timeout.future"], capsys
    )
    assert exit_code == 0
    assert captured.out.strip() == "false"

    exit_code, captured = _run_config(
        config_path, ["set", "phase_v2.limit_orders.fallback_to_market_on_timeout.future", "true"], capsys
    )
    assert exit_code == 0
    assert "False -> True" in captured.out

    # equity is untouched by the partial override above.
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["limit_orders"]["fallback_to_market_on_timeout"] == {
        "equity": True,
        "future": True,
    }


# --- config preset (V5.1 Phase 1) --------------------------------------------


def test_config_preset_list_shows_available_names_and_marks_active(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["preset", "--list"], capsys)

    assert exit_code == 0
    lines = captured.out.strip().splitlines()
    assert "aggressive" in lines
    assert "moderate (active)" in lines


def test_config_preset_show_prints_one_presets_overrides(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["preset", "--show", "aggressive"], capsys)

    assert exit_code == 0
    assert json.loads(captured.out) == {
        "phase_v2.gating_network.baseline_weight": 0.75,
        "phase_v2.topology.cache_enabled": True,
    }


def test_config_preset_show_unknown_name_errors(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["preset", "--show", "nonexistent"], capsys)

    assert exit_code == 1
    assert "no such preset" in captured.err


def test_config_preset_apply_dry_run_writes_nothing(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)
    original = config_path.read_text(encoding="utf-8")

    exit_code, captured = _run_config(config_path, ["preset", "--apply", "aggressive", "--dry-run"], capsys)

    assert exit_code == 0
    assert "0.25 -> 0.75" in captured.out
    assert "(dry run)" in captured.out
    assert config_path.read_text(encoding="utf-8") == original


def test_config_preset_apply_writes_every_key_and_sets_active(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, _captured = _run_config(config_path, ["preset", "--apply", "aggressive"], capsys)

    assert exit_code == 0
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["phase_v2"]["gating_network"]["baseline_weight"] == 0.75
    assert updated["phase_v2"]["topology"]["cache_enabled"] is True
    assert updated["phase_v2"]["presets"]["active"] == "aggressive"


def test_config_preset_apply_unknown_name_errors_and_leaves_file_untouched(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)
    original = config_path.read_text(encoding="utf-8")

    exit_code, captured = _run_config(config_path, ["preset", "--apply", "nonexistent"], capsys)

    assert exit_code == 1
    assert "no such preset" in captured.err
    assert config_path.read_text(encoding="utf-8") == original


def test_config_preset_apply_refuses_partial_write_when_a_dotted_path_is_missing(tmp_path, capsys):
    # A preset referencing a key that doesn't exist in THIS config must
    # apply none of its keys, not the ones that happened to resolve first -
    # "apply the whole preset or none" (_dispatch_config_preset_command()'s
    # own docstring).
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "phase_v2": {
                    "gating_network": {"baseline_weight": 0.25},
                    "presets": {
                        "active": "broken",
                        "broken": {
                            "phase_v2.gating_network.baseline_weight": 0.9,
                            "phase_v2.does_not_exist": 1,
                        },
                    },
                }
            },
            indent=4,
        ),
        encoding="utf-8",
    )
    original = config_path.read_text(encoding="utf-8")

    exit_code, captured = _run_config(config_path, ["preset", "--apply", "broken"], capsys)

    assert exit_code == 1
    assert "no such config key" in captured.err
    assert config_path.read_text(encoding="utf-8") == original


def test_config_preset_bare_command_dumps_whole_presets_block(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["preset"], capsys)

    assert exit_code == 0
    assert json.loads(captured.out)["active"] == "moderate"


def test_config_preset_mutually_exclusive_flags_rejected():
    parser = aq_cli.build_parser()
    try:
        parser.parse_args(["config", "preset", "--list", "--show", "aggressive"])
        raise AssertionError("expected SystemExit for mutually exclusive preset flags")
    except SystemExit:
        pass


def test_config_keys_lists_every_leaf(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["keys"], capsys)

    assert exit_code == 0
    keys = captured.out.strip().splitlines()
    assert "phase_v2.gating_network.baseline_weight" in keys
    assert "phase_v2.gating_network.learned_model_enabled" in keys
    assert "phase_v2.retraining.eligible_severities" in keys


def test_config_keys_scoped_to_prefix(tmp_path, capsys):
    config_path = _config_fixture(tmp_path)

    exit_code, captured = _run_config(config_path, ["keys", "phase_v2.gating_network"], capsys)

    assert exit_code == 0
    keys = captured.out.strip().splitlines()
    assert set(keys) == {"phase_v2.gating_network.baseline_weight", "phase_v2.gating_network.learned_model_enabled"}


# ---------------------------------------------------------------------------
# aq lean — same _dispatch_json_config_command as aq config, just pointed at
# lean.json; the shared dispatch logic's edge cases (missing key, type
# warning, JSON coercion, ...) are already covered above, so this block only
# confirms the wiring (LEAN_JSON_PATH used, lean_command attr used).
# ---------------------------------------------------------------------------


def _lean_fixture(tmp_path):
    lean_path = tmp_path / "lean.json"
    lean_path.write_text(
        json.dumps({"ib-trading-mode": "paper", "symbol-minute-limit": 10000}, indent=4) + "\n",
        encoding="utf-8",
    )
    return lean_path


def _run_lean(lean_path, argv, capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["lean", *argv])
    with patch("aq_cli.LEAN_JSON_PATH", lean_path):
        exit_code = args.func(args)
    return exit_code, capsys.readouterr()


def test_lean_bare_dumps_entire_file(tmp_path, capsys):
    lean_path = _lean_fixture(tmp_path)

    exit_code, captured = _run_lean(lean_path, [], capsys)

    assert exit_code == 0
    assert json.loads(captured.out) == json.loads(lean_path.read_text(encoding="utf-8"))


def test_lean_get_existing_key(tmp_path, capsys):
    lean_path = _lean_fixture(tmp_path)

    exit_code, captured = _run_lean(lean_path, ["get", "ib-trading-mode"], capsys)

    assert exit_code == 0
    assert captured.out.strip() == "paper"


def test_lean_set_never_warns_about_inference_parallelism_even_with_matching_path(tmp_path, capsys):
    # The inference_parallelism warning must be gated on json_path == CONFIG_PATH,
    # not merely on the dotted-path string matching - prove it by giving
    # lean.json a structurally-identical (if nonsensical) key and confirming
    # `aq lean set` still never prints the warning.
    lean_path = tmp_path / "lean.json"
    lean_path.write_text(
        json.dumps({"phase_v2": {"inference_parallelism": {"enabled": False}}}, indent=4) + "\n",
        encoding="utf-8",
    )

    exit_code, captured = _run_lean(lean_path, ["set", "phase_v2.inference_parallelism.enabled", "true"], capsys)

    assert exit_code == 0
    assert "Problems.md #65" not in captured.err


def test_lean_set_writes_value_and_backup(tmp_path, capsys):
    lean_path = _lean_fixture(tmp_path)
    original = lean_path.read_text(encoding="utf-8")

    exit_code, captured = _run_lean(lean_path, ["set", "ib-trading-mode", "live"], capsys)

    assert exit_code == 0
    assert "paper -> 'live'" in captured.out or "'paper' -> 'live'" in captured.out
    assert json.loads(lean_path.read_text(encoding="utf-8"))["ib-trading-mode"] == "live"
    backup_path = lean_path.with_suffix(".json.bak")
    assert backup_path.exists()
    assert backup_path.read_text(encoding="utf-8") == original


def test_lean_keys_lists_leaves(tmp_path, capsys):
    lean_path = _lean_fixture(tmp_path)

    exit_code, captured = _run_lean(lean_path, ["keys"], capsys)

    assert exit_code == 0
    keys = captured.out.strip().splitlines()
    assert set(keys) == {"ib-trading-mode", "symbol-minute-limit"}


def test_lean_get_missing_key_errors(tmp_path, capsys):
    lean_path = _lean_fixture(tmp_path)

    exit_code, captured = _run_lean(lean_path, ["get", "does-not-exist"], capsys)

    assert exit_code == 1
    assert "no such config key" in captured.err


def test_render_lean_config_renders_from_empty_template_to_out(tmp_path, capsys):
    # base defaults to the real (all-empty) lean.json; render to a tmp file with
    # a tmp env-file supplying one secret - proves wiring end-to-end without
    # writing lean.live.json into the repo.
    env_file = tmp_path / ".env.live"
    env_file.write_text("AETHER_IB_ACCOUNT=U-TEST-123\n", encoding="utf-8")
    out = tmp_path / "lean.live.json"

    parser = aq_cli.build_parser()
    args = parser.parse_args(["render-lean-config", "--out", str(out), "--env-file", str(env_file)])
    exit_code = args.func(args)
    captured = capsys.readouterr()

    assert exit_code == 0
    rendered = json.loads(out.read_text(encoding="utf-8"))
    assert rendered["ib-account"] == "U-TEST-123"
    # field name is reported, secret value is not
    assert "ib-account" in captured.out
    assert "U-TEST-123" not in captured.out


def test_render_lean_config_errors_on_missing_base(tmp_path, capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["render-lean-config", "--base", str(tmp_path / "nope.json"), "--out", str(tmp_path / "o.json")]
    )
    exit_code = args.func(args)
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "not found" in captured.err.lower()


def test_secrets_check_passes_on_clean_repo(capsys):
    # the repo's tracked lean.json ships all-empty, so the guard passes (exit 0)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["secrets-check"])
    exit_code = args.func(args)
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "passed" in captured.out.lower()


def test_audit_log_errors_without_postgres_dsn(monkeypatch, capsys):
    monkeypatch.delenv("AETHER_POSTGRES_DSN", raising=False)
    parser = aq_cli.build_parser()
    args = parser.parse_args(["audit-log"])

    exit_code = args.func(args)
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "AETHER_POSTGRES_DSN" in captured.err


def test_audit_log_prints_matching_entries(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    conn_mock = MagicMock()
    fake_rows = [
        {
            "event_id": "id-1",
            "created_at": "2026-07-17T12:00:00Z",
            "event_type": "order_placement",
            "actor": "system",
            "prev_hash": "0" * 64,
            "hash": "a" * 64,
            "payload": {"symbol": "AAPL"},
        }
    ]
    with patch("psycopg.connect", return_value=conn_mock), \
         patch("audit.fetch_recent_events", return_value=fake_rows):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["audit-log", "--limit", "5"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "order_placement" in captured.out
    assert "AAPL" in captured.out
    conn_mock.close.assert_called_once()


def test_audit_log_verify_reports_intact_chain(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    conn_mock = MagicMock()
    with patch("psycopg.connect", return_value=conn_mock), \
         patch("audit.fetch_all_events_ordered", return_value=[{"event_id": "id-1"}]), \
         patch("audit.verify_chain", return_value=(True, None)):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["audit-log", "--verify"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "intact" in captured.out.lower()


def test_audit_log_verify_reports_broken_chain(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    conn_mock = MagicMock()
    broken_row = {"event_id": "id-2", "event_type": "order_placement", "created_at": "2026-07-17T12:00:01Z"}
    with patch("psycopg.connect", return_value=conn_mock), \
         patch("audit.fetch_all_events_ordered", return_value=[{"event_id": "id-1"}, broken_row]), \
         patch("audit.verify_chain", return_value=(False, 1)):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["audit-log", "--verify"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "CHAIN BROKEN" in captured.err
    assert "id-2" in captured.err


def test_audit_log_verify_empty_table_is_trivially_valid(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    conn_mock = MagicMock()
    with patch("psycopg.connect", return_value=conn_mock), \
         patch("audit.fetch_all_events_ordered", return_value=[]):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["audit-log", "--verify"])
        exit_code = args.func(args)

    assert exit_code == 0


def test_audit_log_connection_failure_returns_error(monkeypatch, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://aether:pw@localhost:5433/aether_quant")
    with patch("psycopg.connect", side_effect=Exception("connection refused")):
        parser = aq_cli.build_parser()
        args = parser.parse_args(["audit-log"])
        exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "connection refused" in captured.err


# --- `aq evaluate` (V5.1 Phase 0) ---


def _evaluate_config(net_performance=True, presets=None, portfolio_book=None):
    config = {
        "phase1": {
            "target": {"ranking": {"min_universe_size": 2}},
            "features": {},
        },
        "phase_v2": {"costs": {"enabled": False}},
    }
    if net_performance:
        config["phase1"]["target"]["ranking"]["net_performance"] = {
            "enabled": True, "top_n": 1, "bottom_n": 1, "rebalance_every_bars": 1,
            "cost_bps_per_side": 0.0, "commission_bps": 0.0, "gross_exposure": 1.0,
            "dollar_neutral": True, "sector_neutral": False, "hysteresis_rank_margin": 0.0,
            "max_weight_per_name": 0.5, "capacity_participation_cap": 0.01,
            "stress_cost_multipliers": [1.0, 2.0], "capacity_top_n_sweep": [1],
        }
    if presets is not None:
        config["phase_v2"]["presets"] = presets
    if portfolio_book is not None:
        config["phase_v2"]["portfolio_book"] = portfolio_book
        config["phase5"] = {"backtest": {"strategy_mode": "long_short"}}
    return config


def _write_tiny_multitask_artifacts(ml_dir, feature_names=("f1", "f2")):
    """A minimal real sequence-model export (conv1d_causal trunk - the only
    trunk layer type inference/exported_model.py::run_exported_sequence_multitask_model()
    supports, see tests/test_exported_model.py::_synthetic_sequence_model_export()
    for the same fixture shape) - `aq evaluate --model sequence` is the CLI
    default, so this is what most of these end-to-end tests exercise."""
    ml_dir.mkdir(parents=True, exist_ok=True)
    model_export = {
        "export": {
            "trunk": [
                {"type": "conv1d_causal", "weight_key": "conv.weight", "bias_key": "conv.bias", "dilation": 1},
                {"type": "relu"},
            ],
            "heads": {
                "rank_20d": [
                    {"type": "linear", "weight_key": "head_rank_20d.weight", "bias_key": "head_rank_20d.bias"},
                ],
            },
            "state_dict": {
                "conv.weight": [[[0.5, -0.5], [0.2, 0.1]]],
                "conv.bias": [0.05],
                "head_rank_20d.weight": [[0.3]],
                "head_rank_20d.bias": [0.4],
            },
        }
    }
    (ml_dir / "sequence_model.json").write_text(json.dumps(model_export), encoding="utf-8")
    (ml_dir / "sequence_feature_schema.json").write_text(
        json.dumps({"model_input_names": list(feature_names), "window_size": 2}), encoding="utf-8"
    )


def _write_tiny_dataset(ml_dir, feature_names=("f1", "f2"), num_tickers=6, num_days=10):
    import numpy as np
    import pandas as pd

    (ml_dir / "datasets").mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(0)
    dates = pd.bdate_range("2020-01-01", periods=num_days)
    rows = []
    for row_date in dates:
        for i in range(num_tickers):
            row = {
                "date": row_date.strftime("%Y-%m-%d"),
                "ticker": f"T{i}",
                "split": "backtest",
                "target_return_1d": float(rng.normal(0, 0.01)),
                "target_return_20d": float(rng.normal(0, 0.03)),
                "liquidity_log_dollar_volume": 15.0 + i,
            }
            for name in feature_names:
                row[name] = float(rng.normal())
            rows.append(row)
    pd.DataFrame(rows).to_csv(ml_dir / "datasets" / "full_dataset.csv", index=False)


def test_evaluate_errors_when_net_performance_not_configured(tmp_path, capsys, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config(net_performance=False)), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--rank-book"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "net_performance is not configured" in captured.err


def test_evaluate_errors_when_dataset_missing(tmp_path, capsys, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", tmp_path / "ml")
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--rank-book"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "full_dataset.csv" in captured.err
    assert "aq train --dataset-only" in captured.err


def test_evaluate_errors_on_unknown_preset(tmp_path, capsys, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(_evaluate_config(presets={"active": "moderate", "moderate": {}})), encoding="utf-8"
    )
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--rank-book", "--preset", "does-not-exist"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "unknown preset" in captured.err
    assert "moderate" in captured.err


def test_evaluate_rank_book_end_to_end_writes_report_and_prints_json(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--rank-book", "--model", "sequence", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert "rank_book" in payload
    assert "net_sharpe" in payload["rank_book"]

    written = json.loads((ml_dir / "evaluation" / "rank_book_simulation.json").read_text(encoding="utf-8"))
    assert written == payload["rank_book"]


def test_evaluate_bare_invocation_defaults_to_rank_book(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Rank book" in captured.out


def test_evaluate_all_flag_runs_every_report(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--all", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert set(payload) == {
        "rank_book", "rank_book_entry_lag_1", "capacity", "stress",
        "calibrated_edge_bps_per_rank_unit", "calibrated_edge_forward_return_column",
        "benchmarks",
    }
    assert (ml_dir / "evaluation" / "capacity_report.json").exists()
    assert (ml_dir / "evaluation" / "cost_stress_report.json").exists()
    # V5.8.0: --all also refreshes the Monte Carlo result (a short fixture dataset writes a SKIPPED status, never crashes)
    assert (ml_dir / "evaluation" / "monte_carlo.json").exists()
    assert (ml_dir / "evaluation" / "benchmark_comparison.json").exists()


def test_evaluate_benchmarks_end_to_end(tmp_path, capsys, monkeypatch):
    """V5.4.4 - `aq evaluate --benchmarks` runs all five baselines over the
    dataset's own close pivot (SPY/TLT present -> public baselines OK) and
    persists ml/evaluation/benchmark_comparison.json."""
    import numpy as np
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)

    # Tiny dataset WITH a close column and SPY/TLT rows so the public
    # baselines compute (the default _write_tiny_dataset has neither).
    (ml_dir / "datasets").mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(0)
    dates = pd.bdate_range("2020-01-01", periods=40)
    rows = []
    for ticker in ("SPY", "TLT", "T0", "T1", "T2", "T3"):
        closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 40)))
        for di, row_date in enumerate(dates):
            rows.append({
                "date": row_date.strftime("%Y-%m-%d"),
                "ticker": ticker,
                "split": "backtest",
                "close": float(closes[di]),
                "target_return_1d": float(rng.normal(0, 0.01)),
                "target_return_20d": float(rng.normal(0, 0.03)),
                "liquidity_log_dollar_volume": 15.0,
                "f1": float(rng.normal()),
                "f2": float(rng.normal()),
            })
    (ml_dir / "datasets" / "full_dataset.csv").write_text(pd.DataFrame(rows).to_csv(index=False))

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--benchmarks", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    strategies = [b["strategy"] for b in payload["benchmarks"]["baselines"]]
    assert strategies == ["momentum", "mean_reversion", "random_entry", "sp500", "60_40"]
    by_strategy = {b["strategy"]: b for b in payload["benchmarks"]["baselines"]}
    assert by_strategy["sp500"]["status"] == "OK"
    assert by_strategy["60_40"]["status"] == "OK"
    assert by_strategy["sp500"]["net_sharpe"] is not None

    written = json.loads((ml_dir / "evaluation" / "benchmark_comparison.json").read_text(encoding="utf-8"))
    assert written == payload["benchmarks"]


def test_evaluate_benchmarks_missing_close_column_degrades_to_skipped(tmp_path, capsys, monkeypatch):
    """V5.4.4 - a dataset without a close column (e.g. an older build)
    must produce SKIPPED public baselines, never a crash."""
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--benchmarks", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    by_strategy = {b["strategy"]: b for b in payload["benchmarks"]["baselines"]}
    assert by_strategy["sp500"]["net_sharpe"] is None
    assert by_strategy["sp500"]["status"].startswith("SKIPPED")
    assert by_strategy["momentum"]["net_sharpe"] is not None


def test_evaluate_calibrate_edge_regresses_on_the_configured_horizon_return(tmp_path, capsys, monkeypatch):
    # V5.1 bug fix: --calibrate-edge previously always regressed on
    # target_return_1d, but execution/cost_model.py::expected_edge_bps()
    # treats the result as the FULL move over phase_v2.costs.horizon_days
    # (default 20) - a ~20x understatement. Default horizon_days=20 must
    # pick target_return_20d, not target_return_1d.
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--calibrate-edge", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["calibrated_edge_forward_return_column"] == "target_return_20d"
    assert "not in dataset" not in captured.err


def test_evaluate_calibrate_edge_falls_back_to_1d_when_horizon_column_missing(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)
    # Drop the 20d column so the configured horizon_days=20 has nothing to
    # regress against - must fall back to target_return_1d with a warning,
    # never crash and never silently mis-regress on a nonexistent column.
    import pandas as pd

    dataset_path = ml_dir / "datasets" / "full_dataset.csv"
    frame = pd.read_csv(dataset_path)
    frame = frame.drop(columns=["target_return_20d"])
    frame.to_csv(dataset_path, index=False)

    config = _evaluate_config()
    config["phase_v2"]["costs"]["horizon_days"] = 20
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--calibrate-edge", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["calibrated_edge_forward_return_column"] == "target_return_1d"
    assert "not in dataset" in captured.err


def test_evaluate_calibrate_book_spread_end_to_end(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--calibrate-book-spread", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    result = payload["book_spread_calibration"]
    assert "calibrated_min_rank_confidence_spread" in result
    assert result["spread_distribution"]["min"] is not None or result["num_dates_used"] == 0

    written = json.loads((ml_dir / "evaluation" / "book_spread_calibration.json").read_text(encoding="utf-8"))
    assert written == result


def test_evaluate_calibrate_confidence_threshold_end_to_end(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--calibrate-confidence-threshold", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    result = payload["confidence_threshold_calibration"]
    assert "calibrated_min_confidence_to_trade" in result
    assert "calibrated_min_confidence_to_trade_book_selected" in result

    written = json.loads((ml_dir / "evaluation" / "confidence_threshold_calibration.json").read_text(encoding="utf-8"))
    assert written == result


def test_evaluate_calibrate_confidence_threshold_alone_does_not_also_run_rank_book(tmp_path, capsys, monkeypatch):
    # Same class of bug --calibrate-book-spread had (development/Problems.md):
    # an opt-in-only flag must be counted in the "was any scope flag
    # given" check, or it silently falls through to also running a full
    # --rank-book simulation.
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--calibrate-confidence-threshold", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert "rank_book" not in payload


def test_evaluate_reconcile_book_history_end_to_end(tmp_path, capsys, monkeypatch):
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    all_dates = sorted(dataset["date"].unique().tolist())
    logged_dates = [all_dates[4], all_dates[7]]  # two mid-range dates, plenty of lookback context available

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    def _allocation_entry(role, raw_rank_score):
        return {
            "role": role,
            "book_role_multiplier": 1.0 if role == "long" else -1.0,
            "predicted_rank_20d": raw_rank_score,
            "rank_head": "blend",
            "raw_rank_score": raw_rank_score,
            "target_weight": 0.5 if role == "long" else -0.5,
            "sector": "Unknown",
        }

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        for date in logged_dates:
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {"T0": _allocation_entry("long", 0.9), "T5": _allocation_entry("short", 0.1)},
            }
            book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-book-history", "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert set(payload) == {
        "mode", "per_date", "summary", "universe_summary", "diversion_summary", "universe_presence_summary",
        "run_metadata",
    }
    assert payload["run_metadata"]["num_runs_detected"] == 1
    assert payload["mode"] == "independent"
    assert payload["summary"]["num_dates"] == 2
    assert len(payload["per_date"]) == 2
    assert {result["date"] for result in payload["per_date"]} == set(logged_dates)
    # This fixture's records carry no "universe" key - the toggle was off.
    assert payload["universe_summary"] == {"num_dates_with_universe_data": 0, "by_security_type": {}}
    # Nor a "book_member_decisions" key - same convention.
    assert payload["diversion_summary"] == {
        "num_records_with_decisions": 0, "total_book_member_dates": 0,
        "action_counts": {}, "reason_counts": {},
    }

    written = json.loads((ml_dir / "evaluation" / "book_history_reconciliation.json").read_text(encoding="utf-8"))
    assert written == payload


def test_evaluate_reconcile_book_history_diversion_summary_end_to_end(tmp_path, capsys, monkeypatch):
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    all_dates = sorted(dataset["date"].unique().tolist())
    logged_dates = [all_dates[4], all_dates[7]]

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    def _allocation_entry(role, raw_rank_score):
        return {
            "role": role,
            "book_role_multiplier": 1.0 if role == "long" else -1.0,
            "predicted_rank_20d": raw_rank_score,
            "rank_head": "blend",
            "raw_rank_score": raw_rank_score,
            "target_weight": 0.5 if role == "long" else -0.5,
            "sector": "Unknown",
        }

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        for date in logged_dates:
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {"T0": _allocation_entry("long", 0.9), "T5": _allocation_entry("short", 0.1)},
                "book_member_decisions": {
                    "T0": {"action": "trade", "reasons": ["trading_eligible_book_selected_directional_signal_above_confidence_threshold"]},
                    "T5": {"action": "simulate", "reasons": ["liquidity_blocked_insufficient_volume_simulate_instead"]},
                },
            }
            book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-book-history", "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    diversion = payload["diversion_summary"]
    assert diversion["num_records_with_decisions"] == 2
    assert diversion["total_book_member_dates"] == 4
    assert diversion["action_counts"] == {"trade": 2, "simulate": 2}
    assert diversion["reason_counts"]["liquidity_blocked_insufficient_volume_simulate_instead"] == 2


def test_evaluate_reconcile_book_history_replay_hysteresis_end_to_end(tmp_path, capsys, monkeypatch):
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    all_dates = sorted(dataset["date"].unique().tolist())
    logged_dates = [all_dates[4], all_dates[7]]

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1, "hysteresis_rank_margin": 0.3})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    def _allocation_entry(role, raw_rank_score):
        return {
            "role": role,
            "book_role_multiplier": 1.0 if role == "long" else -1.0,
            "predicted_rank_20d": raw_rank_score,
            "rank_head": "blend",
            "raw_rank_score": raw_rank_score,
            "target_weight": 0.5 if role == "long" else -0.5,
            "sector": "Unknown",
        }

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        for date in logged_dates:
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {"T0": _allocation_entry("long", 0.9), "T5": _allocation_entry("short", 0.1)},
            }
            book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        [
            "evaluate", "--reconcile-book-history", "--replay-hysteresis",
            "--book-history-path", str(book_history_path), "--json",
        ]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["mode"] == "replay_hysteresis"
    assert len(payload["per_date"]) == 2


def test_evaluate_reconcile_features_end_to_end(tmp_path, capsys, monkeypatch):
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    xom_rows = dataset[dataset["ticker"] == "T3"].copy()
    xom_rows["ticker"] = "XOM"
    dataset = pd.concat([dataset, xom_rows], ignore_index=True)
    dataset.to_csv(ml_dir / "datasets" / "full_dataset.csv", index=False)

    all_dates = sorted(dataset["date"].unique().tolist())
    logged_dates = [all_dates[4], all_dates[7]]

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)

    def _snapshot_for_date(date, ticker, diverge):
        # Pull the true offline row so one feature can be deliberately
        # corrupted to exercise the divergence path.
        row = dataset[(dataset["date"] == date) & (dataset["ticker"] == ticker)].iloc[0]
        snapshot = {"f1": float(row["f1"]), "f2": float(row["f2"]),
                    "liquidity_log_dollar_volume": float(row["liquidity_log_dollar_volume"])}
        if diverge:
            snapshot["f1"] = float(row["f1"]) + 5.0
        return snapshot

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        for index, date in enumerate(logged_dates):
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {},
                "feature_snapshot": {"XOM": _snapshot_for_date(date, "XOM", diverge=(index == 0))},
            }
            book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-features", "--symbol", "xom",
         "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["run_metadata"]["num_dates_reconciled"] == 2
    assert payload["run_metadata"]["num_records_scanned"] == 2
    assert payload["run_metadata"]["num_dates_missing_offline_row"] == 0
    assert payload["summary"]["num_dates"] == 2
    assert payload["summary"]["dates_with_any_divergence"] == 1
    assert payload["summary"]["total_divergences"] == 1
    offender_features = [entry["feature"] for entry in payload["summary"]["features_diverged_most_often"]]
    assert "f1" in offender_features

    written = json.loads((ml_dir / "evaluation" / "feature_reconciliation.json").read_text(encoding="utf-8"))
    assert written == payload


def test_evaluate_reconcile_features_compares_late_bar_classes_with_the_previous_dataset_row(tmp_path, capsys, monkeypatch):
    """Crypto and forex bars close after the equity tick: the features live logs at tick D are the dataset's previous row
    (Problems.md #172). `--dataset` points the tool at a split other than ml/datasets/full_dataset.csv."""
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)
    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    coin_rows = dataset[dataset["ticker"] == "T3"].copy()
    coin_rows["ticker"] = "BTCUSD"
    coin_rows["peer_mean_return_1d"] = [0.001 * (index + 1) for index in range(len(coin_rows))]
    dataset["peer_mean_return_1d"] = 0.0
    other_path = tmp_path / "other_dataset.csv"
    pd.concat([dataset, coin_rows], ignore_index=True).to_csv(other_path, index=False)
    coin_rows = coin_rows.sort_values("date").reset_index(drop=True)

    config = _evaluate_config()
    config.setdefault("phase1", {}).setdefault("universe", {})["assets"] = [
        {"ticker": "BTCUSD", "asset_class": "crypto", "security_type": "crypto"},
    ]
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        for index in (4, 7):
            previous = coin_rows.iloc[index - 1]
            record = {
                "date": str(coin_rows.iloc[index]["date"]),
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {},
                "feature_snapshot": {"BTCUSD": {"f1": float(previous["f1"]), "f2": float(previous["f2"]), "peer_mean_return_1d": float(coin_rows.iloc[index]["peer_mean_return_1d"])}},
            }
            book_history_file.write(json.dumps(record) + "\n")

    args = aq_cli.build_parser().parse_args(
        ["evaluate", "--reconcile-features", "--symbol", "BTCUSD", "--dataset", str(other_path),
         "--book-history-path", str(book_history_path), "--json"]
    )
    assert args.func(args) == 0
    captured = capsys.readouterr().out
    payload = json.loads(captured[captured.index("{"):])
    assert payload["run_metadata"]["num_dates_reconciled"] == 2
    assert payload["summary"]["total_divergences"] == 0


def test_evaluate_reconcile_features_no_snapshots_degrades_cleanly(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        record = {
            "date": "2020-01-06",
            "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
            "allocations": {},
        }
        book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-features", "--symbol", "XOM",
         "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["run_metadata"]["num_dates_reconciled"] == 0
    assert payload["summary"]["num_dates"] == 0


def test_evaluate_reconcile_features_requires_symbol(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--reconcile-features"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "--symbol" in captured.err


def test_evaluate_reconcile_book_history_universe_summary_appears_when_logged(tmp_path, capsys, monkeypatch):
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    all_dates = sorted(dataset["date"].unique().tolist())
    logged_dates = [all_dates[4], all_dates[7]]

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    def _allocation_entry(role, raw_rank_score):
        return {
            "role": role,
            "book_role_multiplier": 1.0 if role == "long" else -1.0,
            "predicted_rank_20d": raw_rank_score,
            "rank_head": "blend",
            "raw_rank_score": raw_rank_score,
            "target_weight": 0.5 if role == "long" else -0.5,
            "sector": "Unknown",
        }

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        for date in logged_dates:
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {"T0": _allocation_entry("long", 0.9), "T5": _allocation_entry("short", 0.1)},
                "universe": {
                    "T0": {"raw_rank_score": 0.9, "feature_ready": True, "reason": None, "trading_eligible": True, "security_type": "equity"},
                    "T1": {"raw_rank_score": None, "feature_ready": False, "reason": "Need 2 bars, have 1", "trading_eligible": True, "security_type": "equity"},
                },
            }
            book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-book-history", "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["universe_summary"]["num_dates_with_universe_data"] == 2
    assert payload["universe_summary"]["by_security_type"]["equity"]["num_symbol_dates"] == 4

    written = json.loads((ml_dir / "evaluation" / "book_history_reconciliation.json").read_text(encoding="utf-8"))
    assert written["universe_summary"] == payload["universe_summary"]


def test_evaluate_reconcile_book_history_missing_file_errors(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-book-history", "--book-history-path", str(tmp_path / "does_not_exist.jsonl")]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "not found" in captured.err


def _reconcile_allocation_entry(role, raw_rank_score):
    return {
        "role": role,
        "book_role_multiplier": 1.0 if role == "long" else -1.0,
        "predicted_rank_20d": raw_rank_score,
        "rank_head": "blend",
        "raw_rank_score": raw_rank_score,
        "target_weight": 0.5 if role == "long" else -0.5,
        "sector": "Unknown",
    }


def _write_two_run_book_history(path, run_0_dates, run_1_dates):
    """Two synthetic backtest runs concatenated into one file, exactly the
    way visualization/book_history.jsonl accumulates real runs forever
    (development/Problems.md #91/#97/#99) - run_1 comes SECOND in the
    file but its dates are chronologically earlier than run_0's own start,
    producing a genuine date-decrease run boundary."""
    with open(path, "w", encoding="utf-8") as book_history_file:
        for date in run_0_dates:
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {"T0": _reconcile_allocation_entry("long", 0.9), "T5": _reconcile_allocation_entry("short", 0.1)},
            }
            book_history_file.write(json.dumps(record) + "\n")
        for date in run_1_dates:
            record = {
                "date": date,
                "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
                "allocations": {"T1": _reconcile_allocation_entry("long", 0.8), "T4": _reconcile_allocation_entry("short", 0.2)},
            }
            book_history_file.write(json.dumps(record) + "\n")


def _setup_two_run_reconcile_fixture(tmp_path, monkeypatch, extra_book_config=None):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    import pandas as pd

    dataset = pd.read_csv(ml_dir / "datasets" / "full_dataset.csv")
    all_dates = sorted(dataset["date"].unique().tolist())
    run_0_dates = [all_dates[2], all_dates[7]]
    run_1_dates = [all_dates[1], all_dates[5]]

    book_config = {"top_n": 1, "bottom_n": 1}
    book_config.update(extra_book_config or {})
    config = _evaluate_config(portfolio_book=book_config)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    book_history_path = tmp_path / "book_history.jsonl"
    _write_two_run_book_history(book_history_path, run_0_dates, run_1_dates)
    return book_history_path, run_0_dates, run_1_dates


def test_evaluate_reconcile_book_history_defaults_to_most_recent_run_only(tmp_path, capsys, monkeypatch):
    book_history_path, _run_0_dates, run_1_dates = _setup_two_run_reconcile_fixture(tmp_path, monkeypatch)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-book-history", "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["mode"] == "independent"
    assert payload["run_metadata"]["num_runs_detected"] == 2
    assert payload["run_metadata"]["selected_run_index"] == 1
    assert {result["date"] for result in payload["per_date"]} == set(run_1_dates)
    assert "all_runs" not in payload


def test_evaluate_reconcile_book_history_replay_hysteresis_also_run_isolated(tmp_path, capsys, monkeypatch):
    book_history_path, _run_0_dates, run_1_dates = _setup_two_run_reconcile_fixture(
        tmp_path, monkeypatch, extra_book_config={"hysteresis_rank_margin": 0.3}
    )

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        [
            "evaluate", "--reconcile-book-history", "--replay-hysteresis",
            "--book-history-path", str(book_history_path), "--json",
        ]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["mode"] == "replay_hysteresis"
    assert payload["run_metadata"]["selected_run_index"] == 1
    # The hysteresis walk must never see run 0's dates at all - a
    # cross-run-contaminated chain would carry held_allocations from run
    # 0's last date into run 1's first date.
    assert {result["date"] for result in payload["per_date"]} == set(run_1_dates)


def test_evaluate_reconcile_book_history_run_index_selects_older_run(tmp_path, capsys, monkeypatch):
    book_history_path, run_0_dates, _run_1_dates = _setup_two_run_reconcile_fixture(tmp_path, monkeypatch)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        [
            "evaluate", "--reconcile-book-history", "--reconcile-run-index", "0",
            "--book-history-path", str(book_history_path), "--json",
        ]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["run_metadata"]["selected_run_index"] == 0
    assert {result["date"] for result in payload["per_date"]} == set(run_0_dates)


def test_evaluate_reconcile_book_history_negative_run_index_normalizes(tmp_path, capsys, monkeypatch):
    book_history_path, run_0_dates, _run_1_dates = _setup_two_run_reconcile_fixture(tmp_path, monkeypatch)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        [
            "evaluate", "--reconcile-book-history", "--reconcile-run-index", "-2",
            "--book-history-path", str(book_history_path), "--json",
        ]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["run_metadata"]["selected_run_index"] == 0  # -2 == index 0 with 2 runs detected
    assert {result["date"] for result in payload["per_date"]} == set(run_0_dates)


def test_evaluate_reconcile_book_history_run_index_out_of_range_errors(tmp_path, capsys, monkeypatch):
    book_history_path, _run_0_dates, _run_1_dates = _setup_two_run_reconcile_fixture(tmp_path, monkeypatch)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        [
            "evaluate", "--reconcile-book-history", "--reconcile-run-index", "5",
            "--book-history-path", str(book_history_path),
        ]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "out of range" in captured.err


def test_evaluate_reconcile_book_history_all_runs_reports_each_independently(tmp_path, capsys, monkeypatch):
    book_history_path, run_0_dates, run_1_dates = _setup_two_run_reconcile_fixture(tmp_path, monkeypatch)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        [
            "evaluate", "--reconcile-book-history", "--reconcile-all-runs",
            "--book-history-path", str(book_history_path), "--json",
        ]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    assert len(payload["all_runs"]) == 2
    assert {r["date"] for r in payload["all_runs"][0]["per_date"]} == set(run_0_dates)
    assert {r["date"] for r in payload["all_runs"][1]["per_date"]} == set(run_1_dates)
    # Top-level default keys are additive alongside all_runs, not replaced
    # by it - they still mirror the most recent run.
    assert {r["date"] for r in payload["per_date"]} == set(run_1_dates)
    assert payload["run_metadata"]["selected_run_index"] == 1


def test_evaluate_reconcile_book_history_tie_break_matches_configured_universe_order(tmp_path, capsys, monkeypatch):
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    (ml_dir / "datasets").mkdir(parents=True, exist_ok=True)

    # B and C share IDENTICAL feature values on every day (a genuine exact
    # tie in the model's raw output, not just close scores - the sequence
    # model reads a 2-bar window, so both bars must match). A and D are
    # clearly lower so the tie between B/C alone decides the single
    # top_n=1 slot.
    dates = pd.bdate_range("2020-01-01", periods=4)
    rows = []
    for i, row_date in enumerate(dates):
        tied_value = 0.5 if i == 3 else 0.1 * i
        for ticker, f1, f2 in [
            ("A", -1.0, -1.0),
            ("B", tied_value, tied_value),
            ("C", tied_value, tied_value),
            ("D", -0.5, -0.5),
        ]:
            rows.append(
                {
                    "date": row_date.strftime("%Y-%m-%d"), "ticker": ticker, "split": "backtest",
                    "target_return_1d": 0.0, "target_return_20d": 0.0,
                    "liquidity_log_dollar_volume": 15.0, "f1": f1, "f2": f2,
                }
            )
    pd.DataFrame(rows).to_csv(ml_dir / "datasets" / "full_dataset.csv", index=False)
    test_date = dates[3].strftime("%Y-%m-%d")

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 0})
    config["phase5"]["backtest"]["strategy_mode"] = "long_flat"
    # Configured universe order puts C before B - the dataset's own CSV
    # row order (and hence pandas groupby order) puts B before C. If the
    # tie-break fix (development/Problems.md #91/#97/#99) works,
    # reconciliation must follow the CONFIGURED order (C wins), not the
    # dataset's natural row order (which would pick B).
    config["phase1"]["universe"] = {"assets": [{"ticker": "C"}, {"ticker": "B"}, {"ticker": "A"}, {"ticker": "D"}]}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    book_history_path = tmp_path / "book_history.jsonl"
    with open(book_history_path, "w", encoding="utf-8") as book_history_file:
        record = {
            "date": test_date,
            "rank_signal_policy": {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"], "demoted": [], "normalization": "cross_sectional"},
            "allocations": {"C": _reconcile_allocation_entry("long", 0.9)},
        }
        book_history_file.write(json.dumps(record) + "\n")

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--reconcile-book-history", "--book-history-path", str(book_history_path), "--json"]
    )
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    result = payload["per_date"][0]
    assert result["role_mismatches"] == []
    assert result["symbols_only_logged"] == []
    assert result["symbols_only_offline"] == []


def test_evaluate_calibrate_book_spread_respects_long_flat_strategy_mode(tmp_path, capsys, monkeypatch):
    # strategy_mode != "long_short" must force bottom_n to 0 (long-only),
    # the same enforcement main.py's own portfolio_book_effective_bottom_n
    # applies live - a book with no short side never disengages on the
    # spread gate at all (build_rank_based_book()'s bottom_n==0 path never
    # reaches the spread check), so num_dates_skipped_thin_universe should
    # reflect only genuine thin-universe dates, never a missing short leg.
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir, num_tickers=6, num_days=10)

    config = _evaluate_config(portfolio_book={"top_n": 1, "bottom_n": 1})
    config["phase5"]["backtest"]["strategy_mode"] = "long_flat"
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--calibrate-book-spread", "--json"])
    exit_code = args.func(args)

    captured = capsys.readouterr()
    assert exit_code == 0
    payload = json.loads(captured.out)
    # A long-only book (no short leg requested) never has a spread to
    # measure at all - every date is excluded, not a crash.
    assert payload["book_spread_calibration"]["num_dates_used"] == 0


def test_evaluate_preset_overlay_never_writes_config_json(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)

    preset = {"phase1.target.ranking.net_performance.top_n": 2}
    config_path = tmp_path / "config.json"
    original_text = json.dumps(_evaluate_config(presets={"active": "aggressive", "aggressive": preset}))
    config_path.write_text(original_text, encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--rank-book", "--preset", "aggressive", "--json"])
    exit_code = args.func(args)

    capsys.readouterr()
    assert exit_code == 0
    # config.json on disk is byte-for-byte untouched - --preset is an
    # in-memory overlay only, never a write.
    assert config_path.read_text(encoding="utf-8") == original_text


def test_apply_preset_in_memory_leaves_the_original_config_dict_untouched():
    original = _evaluate_config()
    preset = {"phase1.target.ranking.net_performance.top_n": 99}

    overlaid = aq_cli._apply_preset_in_memory(original, preset)

    assert original["phase1"]["target"]["ranking"]["net_performance"]["top_n"] == 1
    assert overlaid["phase1"]["target"]["ranking"]["net_performance"]["top_n"] == 99


# --- V5.5.0 `aq evaluate` flags: --audit-backtest / --as-live / --factor-exposure / --calibrate-volatility-threshold ---


def _write_synthetic_lean_run(run_dir):
    """Smallest Lean run folder `aq evaluate --audit-backtest` can read."""
    run_dir.mkdir(parents=True)
    points = [[1546300800 + 86400 * i, 100000.0 + 40 * i, 0, 0, 100000.0 + 40 * i + (7 if i % 2 else -5)] for i in range(40)]
    result = {
        "charts": {
            "Strategy Equity": {"series": {"Equity": {"values": points}}},
            "Exposure": {"series": {"Forex - Short Ratio": {"values": [[1, -0.4], [2, -0.2]]}}},
        },
        "statistics": {"Sharpe Ratio": "-1.0", "Net Profit": "-1.0%", "Total Orders": "2"},
        "orders": {
            "1": {
                "symbol": {"value": "AMZN"}, "createdTime": "2019-01-02T20:00:00Z", "lastFillTime": "2019-01-08T20:00:00Z",
                "type": 1, "direction": 0, "status": 3, "securityType": 1,
            },
            "2": {
                "symbol": {"value": "AMZN"}, "createdTime": "2019-01-03T20:00:00Z", "lastFillTime": "2019-01-09T20:00:00Z",
                "type": 1, "direction": 0, "status": 3, "securityType": 1,
            },
        },
        "totalPerformance": {"closedTrades": []},
    }
    (run_dir / "424242.json").write_text(json.dumps(result), encoding="utf-8")
    (run_dir / "log.txt").write_text("PythonInitializer.Shutdown(): ended", encoding="utf-8")


def test_evaluate_audit_backtest_end_to_end_needs_no_dataset_or_model(tmp_path, capsys, monkeypatch):
    run_dir = tmp_path / "backtests" / "2026-01-01_00-00-00"
    _write_synthetic_lean_run(run_dir)
    ml_dir = tmp_path / "ml"
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--audit-backtest", "--backtest-dir", str(run_dir),
         "--book-history-path", str(tmp_path / "missing_book_history.jsonl"), "--json"]
    )
    exit_code = args.func(args)

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["run_id"] == "424242"
    assert payload["orders"]["num_overlapping_limit_pairs"] == 1
    assert payload["teardown"]["shutdown_ended"] is True
    written = json.loads((ml_dir / "evaluation" / "backtest_audit.json").read_text(encoding="utf-8"))
    assert written["run_id"] == "424242"


def test_evaluate_audit_backtest_prints_a_readable_summary(tmp_path, capsys, monkeypatch):
    run_dir = tmp_path / "backtests" / "2026-01-01_00-00-00"
    _write_synthetic_lean_run(run_dir)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", tmp_path / "ml")
    monkeypatch.setattr(aq_cli, "ROOT_DIR", tmp_path)  # newest-folder default resolves under backtests/

    args = aq_cli.build_parser().parse_args(["evaluate", "--audit-backtest"])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "Backtest audit: 2026-01-01_00-00-00" in out
    assert "overlapping same-symbol orders: 1" in out
    assert "engine teardown" in out


def test_evaluate_audit_backtest_errors_cleanly_without_a_run(tmp_path, capsys, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", tmp_path / "ml")
    monkeypatch.setattr(aq_cli, "ROOT_DIR", tmp_path)

    args = aq_cli.build_parser().parse_args(["evaluate", "--audit-backtest"])
    assert args.func(args) == 1
    assert "no backtest folder found" in capsys.readouterr().err

    empty = tmp_path / "backtests" / "2026-01-01_00-00-00"
    empty.mkdir(parents=True)
    args = aq_cli.build_parser().parse_args(["evaluate", "--audit-backtest", "--backtest-dir", str(empty)])
    assert args.func(args) == 1
    assert "no Lean result JSON" in capsys.readouterr().err


def _write_dataset_with_close(ml_dir, num_tickers=24, num_days=60):
    import numpy as np
    import pandas as pd

    (ml_dir / "datasets").mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(1)
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2020-01-01", periods=num_days)]
    tickers = ["SPY"] + [f"T{i}" for i in range(num_tickers - 1)]
    closes = 100.0 * np.cumprod(1.0 + rng.normal(0, 0.012, (num_days, num_tickers)), axis=0)
    rows = []
    for t_index, ticker in enumerate(tickers):
        for d_index, row_date in enumerate(dates):
            close = closes[d_index, t_index]
            nxt = closes[d_index + 1, t_index] if d_index + 1 < num_days else close
            rows.append(
                {
                    "date": row_date, "ticker": ticker, "split": "backtest", "close": float(close),
                    "target_return_1d": float(nxt / close - 1.0), "target_return_20d": float(rng.normal(0, 0.03)),
                    "liquidity_log_dollar_volume": 15.0, "f1": float(rng.normal()), "f2": float(rng.normal()),
                }
            )
    pd.DataFrame(rows).to_csv(ml_dir / "datasets" / "full_dataset.csv", index=False)


def _as_live_config():
    config = _evaluate_config()
    config["phase1"]["target"]["ranking"]["min_universe_size"] = 10
    config["phase1"]["universe"] = {
        "assets": [{"ticker": "SPY", "security_type": "equity"}]
        + [{"ticker": f"T{i}", "security_type": "crypto" if i % 5 == 0 else "equity"} for i in range(23)]
    }
    config["phase_v2"]["rank_signal"] = {"heads": {"rank_20d": 1.0}, "model_priority": ["sequence"]}
    config["phase_v2"]["portfolio_book"] = {
        "top_n": 3, "bottom_n": 3, "rebalance_every_bars": 5, "hysteresis_rank_margin": 0.05,
        "min_rank_confidence_spread": 0.0,
        "neutrality": {"dollar_neutral": True, "sector_neutral": False, "gross_exposure_cap": 1.0,
                       "max_weight_per_name": 0.2, "sector_max_net_weight": 0.15},
    }
    config["phase_v2"]["exits"] = {"enabled": True, "max_holding_bars": 20}
    config["phase_v2"]["costs"] = {"enabled": False, "impact_model": {"enabled": False, "eta": 0.5}}
    config["phase6"] = {"risk": {"max_position_weight": 0.12}}
    return config


def test_evaluate_as_live_reports_next_to_the_idealized_run(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_dataset_with_close(ml_dir)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_as_live_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    args = aq_cli.build_parser().parse_args(["evaluate", "--rank-book", "--as-live", "--json"])
    assert args.func(args) == 0

    payload = json.loads(capsys.readouterr().out)
    assert {"rank_book", "rank_book_entry_lag_1", "rank_book_as_live"} <= set(payload)
    as_live = payload["rank_book_as_live"]
    assert as_live["idealized_net_sharpe"] == payload["rank_book"]["net_sharpe"]
    assert as_live["legacy_sleeve"] == "excluded_zero_alpha"
    assert as_live["late_bar_asset_classes_lagged_one_day"] == ["crypto", "forex"]
    assert "num_vetoed_rebalances" in as_live["as_live"]
    assert "as_live_with_impact_model" in as_live  # the impact variant always rides along when configured
    assert (ml_dir / "evaluation" / "rank_book_simulation_as_live.json").exists()


def test_evaluate_as_live_alone_does_not_also_default_to_the_idealized_report(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_dataset_with_close(ml_dir)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_as_live_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    args = aq_cli.build_parser().parse_args(["evaluate", "--as-live", "--json"])
    assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "rank_book_as_live" in payload
    assert "rank_book" not in payload  # a given flag means a bare run must not ALSO default to --rank-book
    assert not (ml_dir / "evaluation" / "rank_book_simulation.json").exists()


def test_evaluate_factor_exposure_end_to_end(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_dataset_with_close(ml_dir)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_as_live_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    args = aq_cli.build_parser().parse_args(["evaluate", "--factor-exposure", "--json"])
    assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    factor = payload["factor_exposure"]
    assert factor["status"] == "OK"
    assert set(factor["loadings"]) == {"market", "momentum"}
    assert (ml_dir / "evaluation" / "factor_exposure.json").exists()


def test_evaluate_factor_exposure_skips_cleanly_without_a_close_column(tmp_path, capsys, monkeypatch):
    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    _write_tiny_dataset(ml_dir)  # no close column
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(_evaluate_config()), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    args = aq_cli.build_parser().parse_args(["evaluate", "--factor-exposure", "--calibrate-volatility-threshold", "--json"])
    assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["factor_exposure"]["status"] == "SKIPPED"
    assert payload["volatility_threshold_calibration"]["status"] == "SKIPPED"


def test_evaluate_calibrate_volatility_threshold_suggests_a_crypto_override(tmp_path, capsys, monkeypatch):
    import numpy as np
    import pandas as pd

    ml_dir = tmp_path / "ml"
    _write_tiny_multitask_artifacts(ml_dir)
    (ml_dir / "datasets").mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2)
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2020-01-01", periods=140)]
    rows = []
    for ticker, daily_vol in (("BTC", 0.07), ("AAA", 0.01), ("BBB", 0.011)):
        closes = 100.0 * np.cumprod(1.0 + rng.normal(0, daily_vol, len(dates)))
        rows += [
            {"date": d, "ticker": ticker, "split": "backtest", "close": float(c), "target_return_1d": 0.0,
             "f1": 0.0, "f2": 0.0, "liquidity_log_dollar_volume": 15.0}
            for d, c in zip(dates, closes, strict=False)
        ]
    pd.DataFrame(rows).to_csv(ml_dir / "datasets" / "full_dataset.csv", index=False)
    config = _evaluate_config()
    config["phase1"]["universe"] = {
        "assets": [
            {"ticker": "BTC", "security_type": "crypto"},
            {"ticker": "AAA", "security_type": "equity"},
            {"ticker": "BBB", "security_type": "equity"},
        ]
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", config_path)
    monkeypatch.setattr(aq_cli, "ML_DIR", ml_dir)
    monkeypatch.setattr("generate_evaluation_report.update_readme_evaluation_sections", lambda *a, **kw: False)

    args = aq_cli.build_parser().parse_args(["evaluate", "--calibrate-volatility-threshold", "--json"])
    assert args.func(args) == 0
    report = json.loads(capsys.readouterr().out)["volatility_threshold_calibration"]
    assert report["suggested_config"]["crypto"] > 0.45
    assert "equity" not in report["suggested_config"]
    assert (ml_dir / "evaluation" / "volatility_threshold_calibration.json").exists()


def test_new_v550_evaluate_flags_are_parsed_and_not_part_of_all():
    parser = aq_cli.build_parser()
    args = parser.parse_args(
        ["evaluate", "--as-live", "--audit-backtest", "--backtest-dir", "x", "--factor-exposure",
         "--calibrate-volatility-threshold", "--volatility-threshold-percentile", "0.9"]
    )
    assert args.as_live and args.audit_backtest and args.factor_exposure and args.calibrate_volatility_threshold
    assert args.backtest_dir == "x" and args.volatility_threshold_percentile == 0.9
    defaults = parser.parse_args(["evaluate", "--all"])
    assert not (defaults.as_live or defaults.audit_backtest or defaults.factor_exposure or defaults.calibrate_volatility_threshold)


def test_read_dataset_rows_keeps_only_requested_columns_ticker_and_eligible_rows(tmp_path):
    csv = tmp_path / "full_dataset.csv"
    csv.write_text(
        "date,ticker,training_eligible,f1,f2,unused\n"
        "2020-01-01,A,True,1,2,x\n2020-01-01,B,True,3,4,y\n2020-01-02,A,False,5,6,z\n2020-01-02,B,True,7,8,w\n",
        encoding="utf-8",
    )

    narrow = aq_cli._read_dataset_rows(csv, columns=["date", "ticker", "training_eligible", "f1"], only_training_eligible=True, chunksize=2)
    assert list(narrow.columns) == ["date", "ticker", "training_eligible", "f1"]
    assert narrow["f1"].tolist() == [1, 3, 7]
    only_a = aq_cli._read_dataset_rows(csv, ticker="A", chunksize=1)
    assert only_a["ticker"].unique().tolist() == ["A"] and len(only_a) == 2 and "unused" in only_a.columns


def test_reconciliation_dataset_columns_cover_every_model_input_of_the_shipped_schemas(tmp_path, monkeypatch):
    for filename, names in (("sequence_feature_schema.json", ["a", "b"]), ("multitask_feature_schema.json", ["b", "c"])):
        (tmp_path / filename).write_text(json.dumps({"model_input_names": names}), encoding="utf-8")
    monkeypatch.setattr(aq_cli, "ML_DIR", tmp_path)
    monkeypatch.setattr(aq_cli, "_EVALUATE_MODEL_ARTIFACTS", {
        "sequence": ("sequence_model.json", "sequence_feature_schema.json"),
        "multitask": ("multitask_model.json", "multitask_feature_schema.json"),
        "absent": ("x.json", "missing_schema.json"),
    })

    assert aq_cli._reconciliation_dataset_columns() == ["a", "b", "c", "date", "ticker", "training_eligible"]


def test_evaluate_alpha_proof_writes_the_report_for_the_resolved_run(tmp_path):
    """V6.4.4: `aq evaluate --alpha-proof` resolves the run like every Lean-reading flag and writes alpha_proof.json."""
    parser = aq_cli.build_parser()
    args = parser.parse_args(["evaluate", "--alpha-proof", "--backtest-dir", str(tmp_path)])
    assert args.alpha_proof is True
    report = {"run": tmp_path.name, "periods": {"full": {"n": 3, "alpha": {"alpha_annual": 0.01, "t_hac": 0.5}}},
              "r_alpha1": {"verdict": "not demonstrated", "failed": ["x"]}}
    written = {}
    with patch("aq_cli._resolve_lean_run_dir", return_value=tmp_path), patch(
        "evaluation.alpha_proof.alpha_proof_report", return_value=report
    ), patch("aq_cli._write_evaluation_json", side_effect=lambda path, payload: written.update({str(path): payload})):
        assert aq_cli.cmd_evaluate(args) == 0
    by_name = {Path(path).name: payload for path, payload in written.items()}
    assert set(by_name) == {"alpha_proof.json", f"alpha_proof_{tmp_path.name}.json"}
    assert by_name["alpha_proof.json"]["r_alpha1"]["verdict"] == "not demonstrated" and by_name["alpha_proof.json"]["computed_at"]


# ---------------------------------------------------------------------------
# V6.7.1: backtest freeze and publish (#419), book history (#418), the light hypothesis profile (#420), config fallbacks
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _frozen_configs_in_tmp(request, tmp_path_factory):
    """`aq backtest` freezes config.json under ML_DIR/evaluation/run_configs; keep every backtest test out of the real ml/."""
    if "backtest" not in request.node.name:
        yield
        return
    with patch("aq_cli.ML_DIR", tmp_path_factory.mktemp("ml")):
        yield


def _lean_ready():
    return patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch("aq_cli._ensure_local_lean_engine_image", return_value=True)


def test_backtest_dry_run_prints_the_command_and_freezes_nothing(capsys):
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch("aq_cli._ensure_local_lean_engine_image") as ensure:
        assert _parse_and_dispatch(["backtest", "--dry-run", "--no-publish"], run_mock) == 0
    ensure.assert_not_called()  # a dry run neither builds the Lean image nor needs Docker
    out = capsys.readouterr().out
    assert "backtest . --image" in out and "publishing off" in out
    run_mock.assert_not_called()
    assert not (aq_cli.ML_DIR / "evaluation" / "run_configs").exists()


def test_backtest_freezes_its_config_under_the_new_run_and_no_publish_leaves_the_readme(tmp_path, capsys):
    lean, image = _lean_ready()
    readme = MagicMock(return_value=True)
    with lean, image, patch("aq_cli._lean_run_names", side_effect=[{"2026-01-01_00-00-00"}, {"2026-01-01_00-00-00", "2026-02-02_10-00-00"}]), patch(
        "generate_backtest_report.update_readme_from_latest_backtest", readme
    ):
        assert _parse_and_dispatch(["backtest", "--no-publish"], MagicMock(return_value=0)) == 0
    frozen = aq_cli.ML_DIR / "evaluation" / "run_configs"
    assert (frozen / "2026-02-02_10-00-00.json").read_bytes() == aq_cli.CONFIG_PATH.read_bytes() and not (frozen / "_pending.json").exists()
    out = capsys.readouterr().out
    assert "froze this run's config" in out and "--backtest-dir 2026-02-02_10-00-00" in out
    readme.assert_not_called()


def test_backtest_without_a_new_run_folder_keeps_the_pending_config(capsys):
    lean, image = _lean_ready()
    with lean, image, patch("aq_cli._lean_run_names", return_value=set()), patch("generate_backtest_report.update_readme_from_latest_backtest", return_value=False):
        assert _parse_and_dispatch(["backtest", "--no-publish"], MagicMock(return_value=1)) == 1
    assert (aq_cli.ML_DIR / "evaluation" / "run_configs" / "_pending.json").exists()
    assert "<run>" in capsys.readouterr().out


def test_lean_run_names_lists_run_folders_only(tmp_path):
    (tmp_path / "backtests" / "2026-01-01_00-00-00").mkdir(parents=True)
    (tmp_path / "backtests" / "notes.txt").write_text("x", encoding="utf-8")
    with patch("aq_cli.ROOT_DIR", tmp_path):
        assert aq_cli._lean_run_names() == {"2026-01-01_00-00-00"}
    with patch("aq_cli.ROOT_DIR", tmp_path / "none"):
        assert aq_cli._lean_run_names() == set()


def _note(tmp_path, config, frozen=True, run="2026-03-03_00-00-00"):
    ml = tmp_path / "ml"
    (ml / "evaluation" / "run_configs").mkdir(parents=True, exist_ok=True)
    root_config = tmp_path / "config.json"
    root_config.write_text(json.dumps({"phase_v2": {}}), encoding="utf-8")
    if frozen:
        (ml / "evaluation" / "run_configs" / f"{run}.json").write_text(json.dumps(config), encoding="utf-8")
    with patch("aq_cli.ML_DIR", ml), patch("aq_cli.CONFIG_PATH", root_config), patch("aq_cli._resolve_lean_run_dir", return_value=tmp_path / run):
        return aq_cli._book_history_note(tmp_path / "older.jsonl")


def test_the_book_history_note_says_when_the_file_is_an_older_runs(tmp_path):
    assert _note(tmp_path, {"phase_v2": {"target_weights": {"enabled": False}}}) == "book history: older.jsonl"
    note = _note(tmp_path, {"phase_v2": {"target_weights": {"enabled": True}}})
    assert "older member-book run's" in note and "2026-03-03_00-00-00 traded target weights (2026-03-03_00-00-00.json)" in note and "--book-history-path" in note
    assert _note(tmp_path / "b", {}, frozen=False) == "book history: older.jsonl", "no frozen config: config.json, a member-book config"


def test_the_book_history_note_is_silent_on_an_unreadable_config_and_without_runs(tmp_path):
    broken = tmp_path / "config.json"
    broken.write_text("{", encoding="utf-8")
    with patch("aq_cli.ML_DIR", tmp_path / "ml"), patch("aq_cli.CONFIG_PATH", broken), patch("aq_cli._resolve_lean_run_dir", return_value=None):
        assert aq_cli._book_history_note(tmp_path / "x.jsonl") is None
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"phase_v2": {"target_weights": {"enabled": True}}}), encoding="utf-8")
    with patch("aq_cli.ML_DIR", tmp_path / "ml"), patch("aq_cli.CONFIG_PATH", good), patch("aq_cli._resolve_lean_run_dir", return_value=None):
        assert "the latest run traded target weights" in aq_cli._book_history_note(tmp_path / "x.jsonl")


def test_the_default_book_history_path_prints_its_note(tmp_path, capsys):
    per_run = tmp_path / "visualization" / "book_history"
    per_run.mkdir(parents=True)
    (per_run / "a.jsonl").write_text("", encoding="utf-8")
    (per_run / "b.jsonl").write_text("", encoding="utf-8")
    with patch("aq_cli.ROOT_DIR", tmp_path), patch("aq_cli._book_history_note", return_value="book history: b.jsonl"):
        assert aq_cli._default_book_history_path({}).name == "b.jsonl"
    assert "book history: b.jsonl" in capsys.readouterr().err
    with patch("aq_cli.ROOT_DIR", tmp_path / "empty"), patch("aq_cli._book_history_note", return_value=None):
        assert aq_cli._default_book_history_path({}).name == "book_history.jsonl"
    assert capsys.readouterr().err == ""


def test_light_hypothesis_sets_the_profile_for_the_child(monkeypatch):
    monkeypatch.delenv("HYPOTHESIS_PROFILE", raising=False)
    with patch("aq_cli._run_captured", return_value=(0, "1 passed")) as run:
        _parse_and_dispatch(["test", "--light-hypothesis", "tests/test_json_safety.py"], MagicMock(return_value=0))
    assert aq_cli.os.environ["HYPOTHESIS_PROFILE"] == "light" and run.called
    monkeypatch.delenv("HYPOTHESIS_PROFILE")


def test_a_run_without_a_frozen_config_says_it_uses_the_current_one(tmp_path, capsys):
    current = {"k": 1}
    assert aq_cli._run_config_for(tmp_path / "2026-01-01_00-00-00", current) is current
    assert "no frozen config for 2026-01-01_00-00-00" in capsys.readouterr().err
    frozen = tmp_path / "ml" / "evaluation" / "run_configs"
    frozen.mkdir(parents=True)
    (frozen / "2026-01-01_00-00-00.json").write_text(json.dumps({"k": 2}), encoding="utf-8")
    with patch("aq_cli.ROOT_DIR", tmp_path):
        assert aq_cli._run_config_for(tmp_path / "2026-01-01_00-00-00", current) == {"k": 2}
    assert capsys.readouterr().err == ""


@pytest.fixture(autouse=True)
def _docker_daemon_up(request):
    """The docker wrappers ask `docker info` first; the wiring tests assume a running daemon."""
    if "docker" not in request.node.name or "daemon" in request.node.name:
        yield
        return
    with patch("aq_cli._docker_running", return_value=True):
        yield


def test_docker_says_when_the_daemon_is_not_running(capsys):
    run_mock = MagicMock(return_value=0)
    with patch("aq_cli.shutil.which", return_value="/bin/docker"), patch("aq_cli._docker_running", return_value=False):
        assert _parse_and_dispatch(["docker", "ps"], run_mock) == 1
    assert "Docker is not running" in capsys.readouterr().err
    run_mock.assert_not_called()


def test_the_docker_daemon_probe(monkeypatch):
    monkeypatch.setattr(aq_cli.subprocess, "run", lambda command, **kwargs: SimpleNamespace(returncode=0))
    assert aq_cli._docker_running() is True
    monkeypatch.setattr(aq_cli.subprocess, "run", lambda command, **kwargs: SimpleNamespace(returncode=1))
    assert aq_cli._docker_running() is False

    def missing(command, **kwargs):
        raise FileNotFoundError(command[0])

    monkeypatch.setattr(aq_cli.subprocess, "run", missing)
    assert aq_cli._docker_running() is False


def test_retrain_offers_exactly_the_orchestrators_stages():
    import re

    source = (aq_cli.ROOT_DIR / "retraining" / "orchestrator.py").read_text(encoding="utf-8")
    assert set(aq_cli.RETRAIN_STAGES) == set(re.findall(r'subparsers\.add_parser\("([^"]+)"\)', source))


def test_backfill_offers_the_targets_it_can_dispatch_and_each_module_defaults_to_a_dry_run():
    import importlib.util

    parser = aq_cli.build_parser()
    for target, module in aq_cli._BACKFILL_MODULE_BY_TARGET.items():
        assert parser.parse_args(["backfill", target]).target == target
        assert importlib.util.find_spec(module) is not None
        source = (aq_cli.ROOT_DIR / (module.replace(".", "/") + ".py")).read_text(encoding="utf-8")
        assert '"--apply"' in source and "default: dry run" in source


# ---------------------------------------------------------------------------
# V6.7.1: every new flag and branch of the existing commands (the 10/10 rubric)
# ---------------------------------------------------------------------------


def _args(argv):
    return aq_cli.build_parser().parse_args(argv)


def test_train_dry_run_names_the_mode_and_its_settings(capsys):
    assert aq_cli.cmd_train(_args(["train", "--multitask-only", "--seed", "3", "--dry-run"])) == 0
    assert "aq train would run: multitask_only with {'multitask_only': True, 'seed': 3, 'memory_profile': 'standard'}" in capsys.readouterr().out
    assert aq_cli.cmd_train(_args(["train", "--dry-run"])) == 0
    assert "full pipeline with {'memory_profile': 'standard'}" in capsys.readouterr().out


def test_test_dispatches_its_verbs_lists_groups_and_refuses_lone_companions(monkeypatch, capsys):
    import aq_testtools

    monkeypatch.setattr(aq_testtools, "run_verb", lambda args: 5)
    assert aq_cli.cmd_test(_args(["test", "where", "risk/kelly.py"])) == 5
    assert aq_cli.cmd_test(_args(["test", "--watch"])) == 2 and "--watch needs --impacted or --paths" in capsys.readouterr().err
    assert aq_cli.cmd_test(_args(["test", "--list-groups"])) == 0 and "--lab " in capsys.readouterr().out
    assert aq_cli.cmd_test(_args(["test", "--list-groups", "--json"])) == 0 and json.loads(capsys.readouterr().out)["lab"] > 10
    monkeypatch.setattr(aq_testtools, "run_repeat", lambda args, extra: 3)
    assert aq_cli.cmd_test(_args(["test", "tests/test_json_safety.py", "--repeat", "2"])) == 3


def test_test_impacted_dry_run_and_watch(monkeypatch, capsys):
    import aq_testtools

    monkeypatch.setattr(aq_testtools, "impacted_tests", list)
    assert aq_cli.cmd_test(_args(["test", "--impacted"])) == 0 and "no test names a changed module" in capsys.readouterr().out
    monkeypatch.setattr(aq_testtools, "impacted_tests", lambda: ["test_json_safety.py"])
    assert aq_cli.cmd_test(_args(["test", "--impacted", "-k", "nan", "--lf", "--dry-run"])) == 0
    out = capsys.readouterr().out
    assert "tests/test_json_safety.py" in out and "-k nan --lf" in out
    impacted = iter([[], ["test_json_safety.py"]])
    monkeypatch.setattr(aq_testtools, "impacted_tests", lambda: next(impacted, []))
    ran = []
    monkeypatch.setattr(aq_testtools, "watch", lambda once: once() + once())
    with patch("aq_cli._run", side_effect=lambda command, **kwargs: ran.append(command) or 4):
        assert aq_cli.cmd_test(_args(["test", "--impacted", "--watch"])) == 4
    assert "nothing impacted yet" in capsys.readouterr().out and ran[-1][-1] == "tests/test_json_safety.py"
    monkeypatch.setattr(aq_testtools, "watch", lambda once: once())
    with patch("aq_cli._run", return_value=0) as run:
        assert aq_cli.cmd_test(_args(["test", "tests/test_json_safety.py", "--watch"])) == 0
    assert "tests/test_json_safety.py" in run.call_args.args[0]


def test_report_lists_runs_and_finds_the_one_result(tmp_path, capsys):
    with patch("aq_cli.ROOT_DIR", tmp_path):
        assert aq_cli.cmd_report(_args(["report"])) == 1 and "no Lean runs" in capsys.readouterr().out
        run = tmp_path / "backtests" / "2026-01-01_00-00-00"
        run.mkdir(parents=True)
        (run / "123.json").write_text("{}", encoding="utf-8")
        (run / "123-summary.json").write_text("{}", encoding="utf-8")
        assert aq_cli.cmd_report(_args(["report"])) == 0 and "2026-01-01_00-00-00  result ids: 123" in capsys.readouterr().out
        with patch("aq_cli._find_quantconnect_lean_binary", return_value="lean"), patch("aq_cli._run", return_value=0) as run_mock:
            assert aq_cli.cmd_report(_args(["report", "2026-01-01_00-00-00"])) == 0
        assert run_mock.call_args.args[0][3].endswith("123.json")
        (run / "456.json").write_text("{}", encoding="utf-8")
        assert aq_cli.cmd_report(_args(["report", "2026-01-01_00-00-00"])) == 2 and "holds 2 results (123, 456)" in capsys.readouterr().err


def test_research_checks_the_signal_first_and_prints_json(tmp_path, capsys):
    bad = tmp_path / "bad.csv"
    bad.write_text("date,ticker,score\n2024-01-01,A,1\n2024-01-01,A,2\n", encoding="utf-8")
    assert aq_cli.cmd_research(_args(["research", "--signal", str(bad)])) == 1 and "has errors" in capsys.readouterr().err
    good = tmp_path / "good.csv"
    good.write_text("date,ticker,score\n2024-01-01,A,1\n2024-01-01,B,2\n", encoding="utf-8")
    report = {"splits": {}}
    with patch("evaluation.research_runners.run_signal_report", return_value=report), patch("aq_cli._write_evaluation_json"):
        assert aq_cli.cmd_research(_args(["research", "--signal", str(good), "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == report


def test_prove_lists_its_specs_and_reports_unfinished_proofs_as_json(tmp_path, capsys):
    (tmp_path / "AetherFormal").mkdir()
    (tmp_path / "AetherFormal" / "Kelly.lean").write_text("theorem x : True := by sorry\n", encoding="utf-8")
    with patch("aq_cli.FORMAL_DIR", tmp_path), patch("aq_cli.ROOT_DIR", tmp_path.parent):
        assert aq_cli.cmd_prove(_args(["prove", "--list"])) == 0 and capsys.readouterr().out.strip() == "Kelly"
        assert aq_cli.cmd_prove(_args(["prove", "--list", "--json"])) == 0 and json.loads(capsys.readouterr().out) == ["Kelly"]
        assert aq_cli.cmd_prove(_args(["prove", "--check-sorry", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["unfinished"][0].endswith("Kelly.lean:1")


def test_api_check_asks_a_running_server(capsys):
    class Response:
        status = 200

        def read(self, size):
            return b'{"status": "ok"}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with patch("urllib.request.urlopen", return_value=Response()):
        assert aq_cli.cmd_api(_args(["api", "--check", "--port", "9"])) == 0
    assert "api at 127.0.0.1:9: 200" in capsys.readouterr().out
    Response.status = 503
    with patch("urllib.request.urlopen", return_value=Response()):
        assert aq_cli.cmd_api(_args(["api", "--check"])) == 1
    import urllib.error

    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
        assert aq_cli.cmd_api(_args(["api", "--check"])) == 1
    assert "is not answering" in capsys.readouterr().err


def test_webui_open_opens_the_browser_for_the_dev_server_and_the_image():
    with patch("webbrowser.open") as opened, patch("aq_cli._run", return_value=0):
        assert aq_cli.cmd_webui(_args(["webui", "--open", "--port", "3100"])) == 0
        assert aq_cli.cmd_webui(_args(["webui", "--docker", "--open", "--port", "3101"])) == 0
    assert [call.args[0] for call in opened.call_args_list] == ["http://localhost:3100", "http://localhost:3101"]


def test_docker_dry_run_down_logs_and_a_missing_docker(capsys):
    with patch("aq_cli._run", return_value=0) as run:
        assert aq_cli.cmd_docker_down(_args(["docker", "down", "--dry-run"])) == 0
        assert capsys.readouterr().out.strip() == "docker compose down"
        with patch("aq_cli.shutil.which", return_value="/bin/docker"), patch("aq_cli._docker_running", return_value=True):
            assert aq_cli.cmd_docker_logs(_args(["docker", "logs", "engine", "--tail", "5", "--follow"])) == 0
        assert run.call_args.args[0] == ["docker", "compose", "logs", "--tail", "5", "-f", "engine"]
    with patch("aq_cli.shutil.which", return_value=None):
        assert aq_cli.cmd_docker_ps(_args(["docker", "ps"])) == 1
    assert "not installed or not on PATH" in capsys.readouterr().err


def test_users_list_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AQ_USERS_FILE", str(tmp_path / "users.json"))
    assert aq_cli.cmd_users(_args(["users", "add", "ana", "--role", "operator", "--accounts", "a1"])) == 0
    capsys.readouterr()
    assert aq_cli.cmd_users(_args(["users", "list", "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == [{"name": "ana", "role": "operator", "accounts": ["a1"]}]


def test_secrets_check_json_reports_its_findings(capsys):
    with patch("aq_cli.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=".env\n")):
        code = aq_cli.cmd_secrets_check(_args(["secrets-check", "--json"]))
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["passed"] is False and any(".env" in problem for problem in report["problems"])


def test_audit_log_exports_and_prints_json(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AETHER_POSTGRES_DSN", "postgresql://x")
    rows = [{"event_id": "1", "created_at": "2026-07-17T12:00:00Z", "event_type": "order_placement", "actor": "system", "payload": {}},
            {"event_id": "2", "created_at": "2026-09-01T12:00:00Z", "event_type": "order_placement", "actor": "system", "payload": {}}]
    out = tmp_path / "audit.jsonl"
    with patch("psycopg.connect", return_value=MagicMock()), patch("audit.fetch_recent_events", return_value=rows):
        assert aq_cli.cmd_audit_log(_args(["audit-log", "--until", "2026-08-01", "--export", str(out)])) == 0
        assert "wrote 1 entries" in capsys.readouterr().out and len(out.read_text(encoding="utf-8").splitlines()) == 1
        assert aq_cli.cmd_audit_log(_args(["audit-log", "--json"])) == 0
    assert [row["event_id"] for row in json.loads(capsys.readouterr().out)] == ["1", "2"]


def test_retrain_dry_run_prints_the_orchestrator_command(capsys):
    assert aq_cli.cmd_retrain(_args(["retrain", "--dry-run", "plan"])) == 0, "after the stage, flags belong to the orchestrator"
    assert capsys.readouterr().out.strip().endswith("-m retraining.orchestrator plan")


def test_paper_readiness_json_needs_postgres_and_reports_the_view(monkeypatch, capsys):
    monkeypatch.setattr(aq_cli, "secret_env", lambda name, default: "", raising=False)
    assert aq_cli.cmd_paper_readiness(_args(["paper-readiness", "--json"])) == 1 and "AETHER_POSTGRES_DSN" in capsys.readouterr().err
    monkeypatch.setattr(aq_cli, "secret_env", lambda name, default: "postgresql://x", raising=False)
    conn = MagicMock()
    for ready, code in ((True, 0), (False, 1)):
        with patch("psycopg.connect", return_value=conn), patch("execution.paper_readiness_report.build_paper_readiness_view", return_value={"ready": ready}):
            assert aq_cli.cmd_paper_readiness(_args(["paper-readiness", "--json"])) == code
        assert json.loads(capsys.readouterr().out) == {"ready": ready}
    assert conn.close.call_count == 2


def test_clean_sends_its_other_targets_to_the_devtools(tmp_path):
    import aq_devtools

    with patch.object(aq_devtools, "clean_paths", return_value=0) as clean, patch("aq_cli.ROOT_DIR", tmp_path):
        assert aq_cli.cmd_clean(_args(["clean", "caches", "--apply", "--yes", "--json"])) == 0
    assert clean.call_args.kwargs == {"apply": True, "assume_yes": True, "as_json": True, "root": tmp_path}


def test_overrides_print_json_status_preview_and_ask_before_loosening(monkeypatch, capsys, tmp_path):
    written = []
    monkeypatch.setattr(aq_cli, "read_manual_trade_lock_override", lambda target: True, raising=False)
    monkeypatch.setattr(aq_cli, "write_manual_trade_lock_override", lambda value, target: written.append(value), raising=False)
    monkeypatch.setattr(aq_cli, "read_kill_switch_manual_override", lambda target: None, raising=False)
    monkeypatch.setattr(aq_cli, "write_kill_switch_manual_override", lambda value, target: written.append(("ks", value)), raising=False)
    monkeypatch.setattr(aq_cli, "CONFIG_PATH", tmp_path / "config.json")
    assert aq_cli.cmd_trade_lock(_args(["trade-lock", "--status", "--json"])) == 0 and json.loads(capsys.readouterr().out)["trade_lock_override"] is True
    assert aq_cli.cmd_trade_lock(_args(["trade-lock", "--off", "--dry-run"])) == 0 and "True -> False in config.json (dry run)" in capsys.readouterr().out
    assert aq_cli.cmd_trade_lock(_args(["trade-lock", "--off"])) == 2 and "pass --yes" in capsys.readouterr().err, "loosening needs --yes without a terminal"
    assert written == []
    assert aq_cli.cmd_kill_switch(_args(["kill-switch", "--status", "--json"])) == 0 and json.loads(capsys.readouterr().out)["kill_switch_override"] is None
    assert aq_cli.cmd_kill_switch(_args(["kill-switch", "--disarm", "--dry-run"])) == 0 and "None -> False" in capsys.readouterr().out
    assert aq_cli.cmd_kill_switch(_args(["kill-switch", "--arm"])) == 0 and written == [("ks", True)], "tightening needs no confirmation"


def test_the_override_audit_never_blocks_the_override(monkeypatch, tmp_path):
    import audit

    monkeypatch.setattr(audit, "AuditQueue", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("no redis")))
    aq_cli._audit_override("trade_lock", True, tmp_path / "config.json")


def test_config_and_lean_validate_get_json_diff_and_preview(tmp_path, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"phase1": {}, "phase_v2": {"a": {"b": 1}}}), encoding="utf-8")
    lean = tmp_path / "lean.json"
    lean.write_text(json.dumps({"ib-password": "", "x": 1}), encoding="utf-8")
    with patch("aq_cli.CONFIG_PATH", config), patch("aq_cli.LEAN_JSON_PATH", lean):
        assert aq_cli.cmd_config(_args(["config", "get", "phase_v2.a", "--json"])) == 0 and json.loads(capsys.readouterr().out) == {"b": 1}
        assert aq_cli.cmd_config(_args(["config", "set", "phase_v2.a.b", "2", "--dry-run"])) == 0 and "1 -> 2 (dry run)" in capsys.readouterr().out
        assert json.loads(config.read_text(encoding="utf-8"))["phase_v2"]["a"]["b"] == 1
        with patch("aq_devtools.cmd_json_diff", return_value=0) as diff:
            assert aq_cli.cmd_config(_args(["config", "diff"])) == 0
        assert diff.call_args.args[0] == config
        with patch("inference.exported_model.resolve_model_ensemble_config"), patch("portfolio.legacy_sleeve.resolve_legacy_signal_params"):
            assert aq_cli.cmd_config(_args(["config", "validate"])) == 0 and "config.json: valid" in capsys.readouterr().out
        with patch("inference.exported_model.resolve_model_ensemble_config", side_effect=KeyError("model")), patch("portfolio.legacy_sleeve.resolve_legacy_signal_params"):
            assert aq_cli.cmd_config(_args(["config", "validate", "--json"])) == 1
        assert "model ensemble: KeyError" in json.loads(capsys.readouterr().out)["problems"][0]
        config.write_text(json.dumps({"phase1": {}}), encoding="utf-8")
        assert aq_cli.cmd_config(_args(["config", "validate"])) == 1 and "phase_v2 is missing" in capsys.readouterr().out
        config.write_text('{"a": 1, "a": 2, "phase1": {}, "phase_v2": {}}', encoding="utf-8")
        assert aq_cli.cmd_config(_args(["config", "validate"])) == 1 and "duplicate key(s) ['a']" in capsys.readouterr().out
        config.write_text('{"a": NaN}', encoding="utf-8")
        assert aq_cli.cmd_config(_args(["config", "validate"])) == 1 and "NaN is not valid JSON" in capsys.readouterr().out
        assert aq_cli.cmd_lean(_args(["lean", "validate"])) == 0 and "lean.json: valid" in capsys.readouterr().out
        assert aq_cli.cmd_lean(_args(["lean", "set", "ib-password", "hunter2"])) == 1 and "is a secret" in capsys.readouterr().err
        assert json.loads(lean.read_text(encoding="utf-8"))["ib-password"] == ""


def test_fetch_ib_and_assets_status_print_json(capsys):
    report = _sample_fetch_report()
    with patch("aq_cli.fetch_adhoc_asset", return_value=report):
        assert aq_cli.cmd_fetch(_args(["fetch", "crypto", "--ticker", "DOGEUSD", "--start", "2023-01-01", "--end", "2023-01-03", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["action"] == report["action"]
    with patch("aq_cli.fetch_adhoc_asset", return_value=_sample_fetch_report(action="no_data_returned", rows_fetched=0)):
        assert aq_cli.cmd_fetch(_args(["fetch", "crypto", "--ticker", "X", "--start", "2023-01-01", "--end", "2023-01-03", "--json"])) == 1
    capsys.readouterr()
    with patch("aq_cli.ib_readiness_status", return_value="disabled"):
        assert aq_cli.cmd_ib(_args(["ib", "status", "--json"])) == 0 and json.loads(capsys.readouterr().out) == {"status": "disabled"}
    with patch("aq_cli.ib_readiness_status", return_value="ready"), patch("aq_cli.attempt_connection", return_value=(False, "timeout")):
        assert aq_cli.cmd_ib(_args(["ib", "status", "--json"])) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "ready", "reachable": False, "detail": "timeout"}
    with patch("monitoring.assets_status.build_assets_status", return_value={"ib_status": "disabled"}):
        assert aq_cli.cmd_assets(_args(["assets", "status", "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == {"ib_status": "disabled"}


def test_evaluate_lists_its_groups_and_refuses_a_lone_companion(capsys):
    assert aq_cli.cmd_evaluate(_args(["evaluate", "--list"])) == 0 and "Monte Carlo:" in capsys.readouterr().out
    assert aq_cli.cmd_evaluate(_args(["evaluate", "--symbol", "SPY"])) == 2
    assert "--symbol needs --reconcile-features" in capsys.readouterr().err


def test_verify_and_docs_sync_print_json(capsys):
    import docs_facts
    from evaluation import verification_matrix

    with patch.object(verification_matrix, "run_quick", return_value=[{"id": "ruff", "exit": 0}]):
        assert aq_cli.cmd_verify(_args(["verify", "--quick", "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": "ruff", "exit": 0}]
    with patch.object(docs_facts, "sync_docs", return_value={"changed": ["README.md: x"], "unknown": []}), patch.object(docs_facts, "tracked_docs", return_value=[]):
        assert aq_cli.cmd_docs_sync(_args(["docs", "sync", "--check", "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["changed"] == ["README.md: x"]


def test_test_workers_flag_sets_the_xdist_worker_count_and_wins_over_parallel():
    captured_mock = MagicMock(return_value=(0, "5 passed in 0.42s"))
    parser = aq_cli.build_parser()
    for argv in (["test", "--workers", "6"], ["test", "--parallel", "--workers", "6"]):
        with patch("aq_cli._run_captured", captured_mock), patch("aq_cli._sync_doc_facts_best_effort"):
            parser.parse_args(argv).func(parser.parse_args(argv))
        cmd = captured_mock.call_args.args[0]
        assert cmd[cmd.index("-n") + 1] == "6" and cmd.count("-n") == 1


def test_test_workers_under_zero_is_a_usage_error(capsys):
    parser = aq_cli.build_parser()
    args = parser.parse_args(["test", "--workers", "0"])
    assert args.func(args) == 2 and "--workers must be 1 or more" in capsys.readouterr().err


def test_test_workers_reach_every_group_under_coverage(tmp_path, monkeypatch):
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / ".coverage"))
    monkeypatch.setattr(aq_cli, "_SUBSYSTEM_TEST_FILES", {"risk": ["a.py"], "meta": ["b.py"]})
    ran = []
    monkeypatch.setattr(aq_cli, "_run", lambda cmd: ran.append(cmd) or 0)
    assert aq_cli._run_coverage(argparse.Namespace(changed=False, risk=False, meta=False, workers=4)) == 0
    groups = [cmd for cmd in ran if "--cov-append" in cmd]
    assert len(groups) == 2 and all(cmd[cmd.index("-n") + 1] == "4" for cmd in groups)
    ran.clear()
    assert aq_cli._run_coverage(argparse.Namespace(changed=False, risk=False, meta=False)) == 0 and all("-n" not in cmd for cmd in ran)
