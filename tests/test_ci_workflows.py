"""V5.3.9 - meta-tests that PIN the CI/release workflow structure.

These guard against silent drift: a job renamed, the vitest run dropped,
the coverage gate removed, or a release publish losing (or accidentally
gaining) its test-visibility wiring would all fail here before the next
push discovers it the hard way. Mirrors the repo's established
meta-test pattern (test_dockerignore_secrets.py, test_secret_scan.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

try:
    import yaml

    HAVE_YAML = True
except ImportError:  # pragma: no cover
    HAVE_YAML = False

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
RELEASE = ROOT / ".github" / "workflows" / "release.yml"

pytestmark = pytest.mark.skipif(not HAVE_YAML, reason="PyYAML not installed")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_research_cycle_runs_daily_shares_the_ledgers_lock_and_writes_only_its_own_file():
    workflow = _load(ROOT / ".github" / "workflows" / "research-cycle.yml")
    forward = _load(ROOT / ".github" / "workflows" / "forward-ledger.yml")
    on = workflow["on"] if "on" in workflow else workflow[True]
    assert on["schedule"][0]["cron"] == "45 22 * * 1-5" and "workflow_dispatch" in on
    assert workflow["concurrency"]["group"] == forward["concurrency"]["group"], "two writers of one branch must not race"
    assert workflow["permissions"] == {"contents": "read"}, "write is the pushing job's, not the workflow's (#357)"
    job = workflow["jobs"]["cycle"]
    assert job["permissions"] == {"contents": "write"}
    assert forward["permissions"] == {"contents": "read"} and forward["jobs"]["append"]["permissions"] == {"contents": "write"}
    assert job["timeout-minutes"] == 15
    text = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "scripts/cycle_daily.py" in text and "git add forward/generations.jsonl" in text
    assert "forward/ledger.jsonl" not in text, "the older chain belongs to forward-ledger.yml"
    assert (ROOT / "scripts" / "cycle_daily.py").exists()
    assert "secrets." not in (ROOT / ".github" / "workflows" / "research-cycle.yml").read_text(encoding="utf-8")


def test_python_compat_checks_the_minimum_python_of_the_sources_and_not_only_that_they_compile():
    steps = _load(CI)["jobs"]["python-compat"]["steps"]
    text = "\n".join(str(step.get("run", "")) for step in steps)
    assert "compileall" in text and "requirements/lock/compat.txt" in text and "-t=3.10-" in text and "--violations" in text
    assert "vermin==" in (ROOT / "requirements" / "lock" / "compat.in").read_text(encoding="utf-8")
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.10"' in pyproject, "the check and the metadata must name the same floor"
    assert "datetime import UTC" not in (ROOT / "evaluation" / "lean_statistics.py").read_text(encoding="utf-8")


def test_formal_workflow_builds_the_proofs_with_read_only_permission_and_runs_on_spec_changes():
    path = ROOT / ".github" / "workflows" / "formal.yml"
    workflow = _load(path)
    on = workflow["on"] if "on" in workflow else workflow[True]
    assert workflow["permissions"] == {"contents": "read"}
    assert "formal/**" in on["push"]["paths"] and "aether_quant/_formal_cases/**" in on["push"]["paths"] and "workflow_dispatch" in on and on["schedule"]
    for modeled in ("audit/hash_chain.py", "execution/order_gate.py", "evaluation/generation_registry.py", "evaluation/forward_ledger.py", "evaluation/research_cells.py"):
        assert modeled in on["push"]["paths"], f"{modeled} is modelled in Lean, so a change to it re-runs the proofs"
    assert "secrets." not in path.read_text(encoding="utf-8")


def test_the_weekly_model_cycle_runs_the_pipeline_and_the_examples_and_writes_only_the_ledger_branch():
    """V6.6.10: the automated pipeline end to end on a free runner, hash-locked, recording one row on forward-ledger."""
    workflow = _load(ROOT / ".github" / "workflows" / "model-cycle.yml")
    on = workflow["on"] if "on" in workflow else workflow[True]
    assert on["schedule"][0]["cron"] == "15 5 * * 1" and "workflow_dispatch" in on and workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["cycle"]
    runs = _scripts(job)
    assert job["permissions"] == {"contents": "write"} and job["timeout-minutes"] <= 60
    for command in ("--require-hashes -r code/requirements/lock/ci.txt", "aq pipeline run --run-id model-cycle", "scripts/build_example_models.py --out example-models",
                    "aq models score example-crypto-mlp", "scripts/model_cycle_row.py", "git push origin forward-ledger"):
        assert command in runs, command
    assert "secrets." not in (ROOT / ".github" / "workflows" / "model-cycle.yml").read_text(encoding="utf-8") and "ml/" not in runs


def test_keepalive_re_enables_the_ledger_workflows_with_one_permission_and_no_secret():
    path = ROOT / ".github" / "workflows" / "keepalive.yml"
    workflow = _load(path)
    on = workflow["on"] if "on" in workflow else workflow[True]
    assert on["schedule"][0]["cron"] == "17 4 1 * *" and "workflow_dispatch" in on
    assert workflow["permissions"] == {}, "no top-level token permission (#357)"
    assert workflow["jobs"]["enable"]["permissions"] == {"actions": "write"}, "it may enable workflows and nothing else"
    text = "\n".join(str(step.get("run", "")) for step in workflow["jobs"]["enable"]["steps"])
    for name in ("forward-ledger.yml", "research-cycle.yml", "model-cycle.yml", "keepalive.yml"):
        assert name in text
    assert "secrets." not in path.read_text(encoding="utf-8") and "git push" not in text


def test_ci_triggers_on_main_push_and_prs():
    ci = _load(CI)
    on = ci["on"] if "on" in ci else ci[True]  # PyYAML parses bare `on` as True
    assert set(on["push"]["branches"]) == {"main"}
    assert "pull_request" in on


def test_ci_python_tests_matrix_includes_windows_and_coverage_gate():
    ci = _load(CI)
    job = ci["jobs"]["python-tests"]
    matrix = job["strategy"]["matrix"]["os"]
    assert "ubuntu-24.04" in matrix and "windows-latest" in matrix

    run_step = next(s for s in job["steps"] if s.get("name", "").startswith("Run full test suite"))
    script = run_step["run"]
    assert 'not lean_backtest' in script
    assert "--cov-fail-under=100" in script, "V6.6.6: every tracked module at 100% (#359)"


def test_ci_python_lint_job_runs_ruff_and_py_compile():
    ci = _load(CI)
    steps = ci["jobs"]["python-lint"]["steps"]
    scripts = [s.get("run", "") for s in steps]
    joined = "\n".join(scripts)
    # V5.3.11 FIX: lint job runs bare `ruff check .` (NOT `aq test --ruff`)
    # because the minimal environment intentionally has no pandas/torch/etc -
    # `aq test --ruff` requires the full package import chain. Local devs use
    # `aq test --ruff`; CI uses bare ruff for speed.
    assert any("ruff check ." in s for s in scripts), "lint job must run ruff directly"
    assert "aq test --ruff" not in joined, "lint job must NOT import aq_cli chain"
    assert any("py_compile main.py" in s for s in scripts)


def test_ci_webui_job_runs_vitest_before_build():
    """The V5.3.9 gap this round closed: 100 frontend tests existed but never
    ran in CI. This pins them to the webui job permanently."""
    ci = _load(CI)
    steps = ci["jobs"]["webui-tests"]["steps"]
    scripts = [s.get("run", "") for s in steps if "run" in s]
    assert any("vitest run --pool=threads" in s for s in scripts), "frontend tests must run in CI"
    build_idx = next(i for i, s in enumerate(scripts) if "build" in s)
    vitest_idx = next(i for i, s in enumerate(scripts) if "vitest run" in s)
    assert vitest_idx < build_idx


def test_release_has_nonblocking_visibility_test_job():
    """User decision (V5.3.9): tag-push releases proceed even when tests
    fail - the tag-tests job exists purely for gap visibility and must NOT
    be wired into the publish jobs' needs chains."""
    release = _load(RELEASE)
    jobs = release["jobs"]
    assert "tag-tests" in jobs

    for publish_job in ("publish-pypi", "publish-docker", "github-release"):
        needs = jobs[publish_job].get("needs") or []
        needs_list = needs if isinstance(needs, list) else [needs]
        assert "tag-tests" not in needs_list, (
            f"{publish_job} must not gate on tag-tests (releases are deliberately non-blocking)"
        )


def test_release_publishes_all_three_targets():
    release = _load(RELEASE)
    for job in ("publish-pypi", "publish-docker", "github-release"):
        assert job in release["jobs"]


def test_the_release_pushes_to_docker_hub_only_when_its_secrets_exist():
    """Docker Hub is a second registry for both images, switched on by DOCKERHUB_TOKEN: without the secret GHCR alone is pushed and the release never fails on it."""
    job = _load(RELEASE)["jobs"]["publish-docker"]
    matrix = job["strategy"]["matrix"]["include"]
    assert {entry["hub_image"] for entry in matrix} == {"docker.io/12leon/aether-quant", "docker.io/12leon/aether-quant-dashboard"}
    steps = job["steps"]
    gate = next(step for step in steps if step.get("id") == "hub")
    assert "DOCKERHUB_TOKEN" in gate["env"]["HUB_TOKEN"]
    logins = [step for step in steps if step.get("uses", "").startswith("docker/login-action@")]
    hub_login = [step for step in logins if "registry" not in step["with"]]
    assert len(logins) == 2 and len(hub_login) == 1
    assert hub_login[0]["if"] == "steps.hub.outputs.enabled == 'true'"
    assert "hub_image" in next(step for step in steps if step.get("id") == "meta")["with"]["images"]


def test_the_release_attaches_only_the_example_models_signed():
    """V6.6.10: `aq models install` downloads these; only the example build's output is uploaded, never anything under ml/."""
    jobs = _load(RELEASE)["jobs"]
    example = jobs["example-models"]
    runs = "\n".join(step.get("run", "") for step in example["steps"])
    assert "scripts/build_example_models.py --out example-models" in runs and "python -m sigstore sign example-models/" in runs
    upload = next(step for step in example["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["with"]["path"] == "example-models/" and "ml/" not in runs and "dist/" not in runs
    assert "example-models" in jobs["github-release"]["needs"] and "tag-tests" not in jobs["github-release"]["needs"]
    downloads = [step["with"]["name"] for step in jobs["github-release"]["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
    assert downloads == ["release-assets", "example-models"]


def test_readme_documents_the_monte_carlo_cli_surface():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "--monte-carlo" in readme
    assert "#### Monte Carlo Simulation" in readme


def test_every_requirements_line_parses_as_a_valid_requirement():
    """Pins the V5.3.10 regression: a PowerShell-mangled append split a
    comment mid-word, leaving `uff check .)` as an unparsable requirement
    that failed the ubuntu install job after 9 seconds. Every non-comment,
    non-empty line of every requirements file must parse."""
    from packaging.requirements import Requirement

    # requirements/lock/*.txt hold hash continuation lines; tests/test_requirement_locks.py checks those
    for req_file in sorted((ROOT / "requirements").glob("*.txt")):
        for line_no, raw in enumerate(
            req_file.read_text(encoding="utf-8").splitlines(), start=1
        ):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            try:
                Requirement(line)
            except Exception as error:
                pytest.fail(f"{req_file.name}:{line_no} invalid requirement {line!r}: {error}")


def test_actionlint_is_pinned_to_a_fixed_version():
    """The first workflows-lint implementation downloaded `latest` via a
    third-party script and then lost the binary between steps (command not
    found). Pinned single-step install + explicit relative invocation."""
    release = _load(RELEASE)
    assert "tag-tests" in release["jobs"]

    ci = _load(CI)
    lint_steps = ci["jobs"]["workflows-lint"]["steps"]
    run_scripts = [s.get("run", "") for s in lint_steps]
    joined = "\n".join(run_scripts)
    assert "actionlint_1.7.7" in joined, "actionlint must be version-pinned"
    assert "./actionlint" in joined, "must invoke the extracted binary explicitly"


# ---------------------------------------------------------------------------
def test_python_newest_runs_the_suite_on_the_workstations_interpreter_from_the_gpu_lock():
    job = _load(CI)["jobs"]["python-newest"]
    setup = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/setup-python@"))
    assert job["runs-on"] == "windows-latest" and job["timeout-minutes"] <= 60 and job["env"] == {"HYPOTHESIS_PROFILE": "light"}
    runs = _scripts(job)
    assert "--require-hashes -r requirements/lock/gpu.txt" in runs and "--no-deps -e ." in runs and 'pytest -m "not lean_backtest"' in runs
    assert setup["with"]["python-version"] == "3.14"
    assert "Programming Language :: Python :: 3.14" in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert (ROOT / "requirements" / "lock" / "gpu.txt").read_text(encoding="utf-8").count("--index-url https://download.pytorch.org/whl/cu1") == 1


# V5.5.0 - the guard jobs added for the offline/live-parity round. Each test
# pins one property that a refactor of ci.yml could silently lose.
# ---------------------------------------------------------------------------

import re  # noqa: E402

V550_JOBS = (
    "fast-guards", "subsystem-matrix", "wheel-smoke", "python-compat", "docker-checks",
    "parity-smoke", "secret-scan",
)
V665_JOBS = ("lite-install", "typecheck", "docs", "notebooks", "bandit", "python-newest")
CODEQL = ROOT / ".github" / "workflows" / "codeql.yml"
SCORECARD = ROOT / ".github" / "workflows" / "scorecard.yml"
PAGES = ROOT / ".github" / "workflows" / "pages.yml"


def _scripts(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_ci_has_every_v550_guard_job_and_the_originals_survive():
    jobs = set(_load(CI)["jobs"])
    assert set(V550_JOBS) <= jobs
    assert {"python-tests", "python-lint", "dependency-audit", "webui-tests", "cli-smoke", "workflows-lint"} <= jobs


def test_the_lowmem_proof_trains_at_full_size_within_the_budget_and_blocks():
    """V6.6.10: the stack's low memory profile is proved on every push, hash-locked, with a timeout, never advisory."""
    job = _load(CI)["jobs"]["lowmem-proof"]
    runs = _scripts(job)
    assert "scripts/lowmem_proof.py --rows 280000 --budget-gb 2.6" in runs and "--require-hashes -r requirements/lock/ci.txt" in runs
    assert job["timeout-minutes"] <= 60 and not job.get("continue-on-error")


def test_every_new_job_has_a_timeout_so_a_hung_runner_cannot_burn_hours():
    jobs = _load(CI)["jobs"]
    missing = [name for name in V550_JOBS if "timeout-minutes" not in jobs[name]]
    assert not missing, f"jobs without timeout-minutes: {missing}"


def test_subsystem_matrix_covers_exactly_the_registered_test_buckets():
    """A bucket added to aq_cli.py::_SUBSYSTEM_TEST_FILES must also join the
    matrix (and vice versa), or its files only ever run in the full tree."""
    import aq_cli

    matrix = _load(CI)["jobs"]["subsystem-matrix"]["strategy"]["matrix"]["subsystem"]
    assert sorted(matrix) == sorted(aq_cli._SUBSYSTEM_TEST_FILES)
    assert _load(CI)["jobs"]["subsystem-matrix"]["strategy"]["fail-fast"] is False
    assert "aq test --${{ matrix.subsystem }}" in _scripts(_load(CI)["jobs"]["subsystem-matrix"])


def test_wheel_smoke_builds_a_real_wheel_and_runs_the_script_outside_the_checkout():
    job = _load(CI)["jobs"]["wheel-smoke"]
    checkout = job["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0, "setuptools-scm needs the tags to version the wheel"
    script = _scripts(job)
    assert "python -m build --wheel" in script
    assert "dist/*.whl" in script
    smoke = next(step for step in job["steps"] if "wheel_smoke.py" in step.get("run", ""))
    assert smoke["working-directory"] == "${{ runner.temp }}", "must run OUTSIDE the checkout, or -e-style masking returns"
    assert "pip install -e" not in script, "an editable install would hide every packaging gap"


def test_python_compat_leg_compiles_on_the_oldest_supported_python():
    job = _load(CI)["jobs"]["python-compat"]
    versions = [step["with"]["python-version"] for step in job["steps"] if "with" in step and "python-version" in step["with"]]
    assert versions == ["3.10"]
    assert "compileall" in _scripts(job)
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.10"' in pyproject, "the compat leg exists because 3.10 is still supported"


def test_docker_checks_lint_validate_and_never_build_the_lean_image():
    job = _load(CI)["jobs"]["docker-checks"]
    script = _scripts(job)
    assert "hadolint/releases/download/v2.12.0/" in script, "hadolint must be version-pinned"
    assert "--failure-threshold error" in script
    assert "docker compose -f docker-compose.yml config -q" in script
    assert "--profile lean config -q" in script
    build_lines = [line for line in script.splitlines() if "docker build" in line or "buildx" in line]
    assert build_lines and all("Dockerfile.lean" not in line for line in build_lines), (
        "Dockerfile.lean's ~40 GB quantconnect/lean base cannot be built on a hosted runner"
    )


def test_advisory_jobs_are_advisory_and_blocking_jobs_are_not():
    jobs = _load(CI)["jobs"]
    for blocking in ("fast-guards", "subsystem-matrix", "wheel-smoke", "python-compat", "docker-checks", "parity-smoke", "secret-scan", *V665_JOBS):
        assert not jobs[blocking].get("continue-on-error"), f"{blocking} must be able to fail the build"
    assert "gitleaks/releases/download/v8.18.4/" in _scripts(jobs["secret-scan"]), "gitleaks must be version-pinned"
    assert "--config .gitleaks.toml" in _scripts(jobs["secret-scan"]), "the scan must use the repo allowlist"
    assert (ROOT / ".gitleaks.toml").is_file()
    # V6.6.5 (#353): the working-tree scan blocks; the history scan is the one advisory step, until its first report is reviewed
    steps = jobs["secret-scan"]["steps"]
    tree = next(s for s in steps if "--no-git" in s.get("run", ""))
    history = next(s for s in steps if "gitleaks detect" in s.get("run", "") and "--no-git" not in s.get("run", ""))
    assert not tree.get("continue-on-error") and history.get("continue-on-error") is True
    assert steps[0]["with"]["fetch-depth"] == 0, "a history scan needs the history"
    audit_step = next(s for s in jobs["webui-tests"]["steps"] if "npm audit" in s.get("run", ""))
    assert not audit_step.get("continue-on-error"), "V6.6.5: npm audit of runtime dependencies blocks"


def test_every_suite_job_installs_the_hash_locked_ci_or_runtime_set():
    """V6.6.7 (#361): the locks carry CPU torch (the default Linux wheel pulls ~2 GB of CUDA) and a hash per file."""
    jobs = _load(CI)["jobs"]
    for name, lock in (("python-tests", "ci"), ("fast-guards", "ci"), ("subsystem-matrix", "ci"), ("parity-smoke", "ci"), ("cli-smoke", "runtime")):
        runs = "\n".join(step.get("run", "") for step in jobs[name]["steps"])
        assert f"--require-hashes -r requirements/lock/{lock}.txt" in runs, name
        assert "download.pytorch.org" not in runs and "-r requirements/requirements.txt" not in runs, name
    for lock in ("ci", "runtime"):
        text = (ROOT / "requirements" / "lock" / f"{lock}.txt").read_text(encoding="utf-8")
        assert "--index-url https://download.pytorch.org/whl/cpu" in text and "+cpu ; sys_platform != 'darwin'" in text, lock


def test_scripts_and_test_files_the_workflows_reference_exist():
    text = CI.read_text(encoding="utf-8")
    for path in set(re.findall(r"(?:scripts|tests)/[A-Za-z0-9_./]+\.py", text)):
        assert (ROOT / path).exists(), f"ci.yml references missing file {path}"


def test_fast_guards_and_parity_smoke_run_the_expected_test_files():
    jobs = _load(CI)["jobs"]
    fast = _scripts(jobs["fast-guards"])
    for name in ("test_ci_workflows", "test_packaging_modules", "test_docs_links", "test_cli_help_surface", "test_v550_parity_fixes", "test_docs_facts", "test_aether_quant_coverage"):
        assert name in fast
    assert "test_subsystem_test_files_maps_every_real_test_file_to_exactly_one_bucket" in fast
    parity = _scripts(jobs["parity-smoke"])
    for name in ("test_backtest_audit", "test_live_parity", "test_legacy_sleeve", "test_volatility_threshold_calibration"):
        assert name in parity
    assert "feature_parity_audit.py --synthetic-only" in parity


def test_dependabot_covers_pip_npm_github_actions_and_docker():
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    assert config["version"] == 2
    ecosystems = {update["package-ecosystem"]: update["directory"] for update in config["updates"]}
    assert ecosystems == {"pip": "/requirements", "npm": "/webui", "github-actions": "/", "docker": "/"}
    docker = next(update for update in config["updates"] if update["package-ecosystem"] == "docker")
    assert docker["ignore"][0]["update-types"] == ["version-update:semver-major", "version-update:semver-minor"], "digest refreshes only"
    assert all(update["schedule"]["interval"] == "weekly" for update in config["updates"])
    grouped = {update["package-ecosystem"] for update in config["updates"] if update.get("groups", {}).get("minor-and-patch", {}).get("update-types") == ["minor", "patch"]}
    assert grouped == {"pip", "npm", "github-actions"}, "V6.7.1 (#415): one grouped minor/patch PR per ecosystem; majors and docker digests stay single"


def test_dev_requirements_pin_the_same_ruff_as_the_lint_job():
    ci_pin = re.search(r"^ruff==([0-9.]+)$", (ROOT / "requirements" / "lock" / "tools.in").read_text(encoding="utf-8"), re.M)
    assert "requirements/lock/tools.txt" in _scripts(_load(CI)["jobs"]["python-lint"])
    dev_pin = re.search(r"^ruff==([0-9.]+)$", (ROOT / "requirements" / "requirements-dev.txt").read_text(encoding="utf-8"), re.M)
    assert ci_pin and dev_pin, "both places must pin ruff exactly"
    assert ci_pin.group(1) == dev_pin.group(1)


def test_agents_md_describes_the_real_ci_not_the_old_single_job_version():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "Python 3.10 → install" not in agents and "setup-python 3.10" not in agents
    assert "Python 3.11" in agents
    for job in ("fast-guards", "wheel-smoke", "subsystem-matrix"):
        assert job in agents



def test_cpp_sanitizers_proves_asan_is_live_then_runs_the_kernel_tests_under_it():
    """V6.6.8 (#380): the OpenSSF dynamic_analysis_unsafe evidence. The canary must abort before a clean run counts, and
    AQ_REQUIRE_CPP_INFERENCE stops the kernel tests from skipping when the build is missing."""
    job = _load(CI)["jobs"]["cpp-sanitizers"]
    assert job["timeout-minutes"] and not job.get("continue-on-error")
    script = _scripts(job)
    assert "--require-hashes -r requirements/lock/sanitize.txt" in script
    assert script.count("AQ_SANITIZE=address,undefined") == 2 and "AQ_ASAN_CANARY=1" in script
    assert "cpp_inference.asan_canary()" in script and 'test "$status" -ne 0' in script and 'grep -q "heap-buffer-overflow"' in script
    assert "libasan.so" in script and "apt-get" not in script
    assert "libstdc++.so.6" in script, "the kernel throws C++ exceptions, which ASan's __cxa_throw interceptor cannot forward without libstdc++ preloaded"
    tests_step = job["steps"][-1]
    assert tests_step["env"]["AQ_REQUIRE_CPP_INFERENCE"] == "1" and "halt_on_error=1" in tests_step["env"]["UBSAN_OPTIONS"]
    assert "tests/test_cpp_inference_kernel.py" in tests_step["run"] and "tests/test_exported_model.py" in tests_step["run"]


def test_v665_jobs_exist_with_timeouts_and_check_what_they_claim():
    jobs = _load(CI)["jobs"]
    assert set(V665_JOBS) <= set(jobs)
    assert not [name for name in V665_JOBS if "timeout-minutes" not in jobs[name]]
    lite = _scripts(jobs["lite-install"])
    assert "python -m build --wheel" in lite and "aq hello --offline" in lite and "pip install -e" not in lite
    assert all(heavy in lite for heavy in ("torch", "lean", "fastapi", "scipy")), "the light install is checked for every heavy package"
    tools = (ROOT / "requirements" / "lock" / "tools.in").read_text(encoding="utf-8")
    assert "scripts/type_completeness.py" in _scripts(jobs["typecheck"]) and re.search(r"^pyright==\d+\.\d+\.\d+$", tools, re.MULTILINE) and "pyright --verifytypes" in _scripts(jobs["typecheck"])
    docs = _scripts(jobs["docs"])
    assert "mkdocs build --strict" in docs and "scripts/build_docs.py --check" in docs and "requirements/lock/docs.txt" in docs
    assert "-r ../requirements-docs.txt" in (ROOT / "requirements" / "lock" / "docs.in").read_text(encoding="utf-8")
    assert "scripts/build_notebooks.py --check --execute" in _scripts(jobs["notebooks"])
    assert "bandit==1.9.4" in tools and "requirements/lock/tools.txt" in _scripts(jobs["bandit"]) and "-lll" in _scripts(jobs["bandit"])
    assert "--cov-report=json" in _scripts(jobs["python-tests"]) and "coverage_badge.py" in _scripts(jobs["python-tests"])
    assert any("--coverage" in s.get("run", "") for s in jobs["webui-tests"]["steps"])


def test_docker_checks_build_and_smoke_the_dashboard_and_scan_with_a_pinned_trivy():
    job = _load(CI)["jobs"]["docker-checks"]
    script = _scripts(job)
    assert "docker build --target dashboard" in script and "/api/health" in script and '"demo":true' in script
    assert "--profile dashboard config -q" in script and "docker-compose.secrets.yml" in script
    trivy = [step for step in job["steps"] if "trivy-action" in step.get("uses", "")]
    assert len(trivy) == 2 and all(step["uses"] == "aquasecurity/trivy-action@57a97c7e7821a5776cebc9bb87c984fa69cba8f1" for step in trivy)
    assert all(step["with"]["exit-code"] == "1" and step["with"]["severity"] == "CRITICAL" for step in trivy)


def test_codeql_scorecard_and_pages_have_least_privilege():
    codeql = _load(CODEQL)
    assert codeql["permissions"] == {"contents": "read"}
    assert codeql["jobs"]["analyze"]["permissions"]["security-events"] == "write"
    assert set(codeql["jobs"]["analyze"]["strategy"]["matrix"]["language"]) == {"python", "javascript-typescript", "actions"}
    scorecard = _load(SCORECARD)
    assert scorecard["permissions"] == "read-all"
    assert any(step.get("with", {}).get("publish_results") is True for step in scorecard["jobs"]["analysis"]["steps"])
    pages = _load(PAGES)
    on = pages.get(True) or pages.get("on")
    assert on["workflow_run"]["workflows"] == ["CI"] and on["workflow_run"]["branches"] == ["main"]
    assert "head_branch == 'main'" in pages["jobs"]["build"]["if"] and "conclusion == 'success'" in pages["jobs"]["build"]["if"]
    assert pages["permissions"] == {"contents": "read"}
    assert pages["jobs"]["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}
    assert "coverage_badge.py" in _scripts(pages["jobs"]["build"]) and "scripts/test_badge.py" in _scripts(pages["jobs"]["build"])
    assert "test-count-drift" not in _load(CI)["jobs"], "the test badge is built from CI's JUnit report (V6.6.6)"
    tests_step = next(step for step in _load(CI)["jobs"]["python-tests"]["steps"] if "--cov-fail-under" in step.get("run", ""))
    assert "--junitxml=coverage-report/junit.xml" in tests_step["run"]
    upload = next(step for step in _load(CI)["jobs"]["python-tests"]["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["with"]["path"].strip() == "coverage-report/", "every coverage output lives in one folder (V6.6.10)"


def test_release_publishes_both_images_with_sbom_and_provenance():
    release = _load(RELEASE)
    docker = release["jobs"]["publish-docker"]
    targets = {entry["target"]: entry["image"] for entry in docker["strategy"]["matrix"]["include"]}
    assert targets == {"engine": "ghcr.io/leon1706-lol/aether-quant", "dashboard": "ghcr.io/leon1706-lol/aether-quant-dashboard"}
    uses = [step.get("uses", "") for step in docker["steps"]]
    assert any(u.startswith("actions/attest-build-provenance@") for u in uses) and any(u.startswith("anchore/sbom-action@") for u in uses)
    pypi_uses = [step.get("uses", "") for step in release["jobs"]["publish-pypi"]["steps"]]
    assert any(u.startswith("actions/attest-build-provenance@") for u in pypi_uses)
    assert "cyclonedx-py" in _scripts(release["jobs"]["publish-pypi"])
    assert "--of JSON -o sbom-wheel.cdx.json" in _scripts(release["jobs"]["publish-pypi"])  # cyclonedx-bom 8.x: -o, no --outfile (4.x had --outfile and no --output-file: the v6.6.5 release)
    assert "cyclonedx-bom==8.0.1" in (ROOT / "requirements" / "lock" / "sbom.in").read_text(encoding="utf-8")



def test_ci_and_release_default_to_a_read_only_token_and_pages_deploys_only_this_repos_pushes():
    """V6.6.5 (#355): CodeQL actions/missing-workflow-permissions, and a fork's branch named main must not reach Pages."""
    for workflow in (".github/workflows/ci.yml", ".github/workflows/release.yml"):
        assert _load(ROOT / workflow)["permissions"] == {"contents": "read"}, workflow
    guard = _load(ROOT / ".github" / "workflows" / "pages.yml")["jobs"]["build"]["if"]
    assert "github.event.workflow_run.event == 'push'" in guard and "head_repository.full_name == github.repository" in guard


def test_the_release_can_run_again_on_a_moved_tag():
    """v6.6.5: the image SBOM step tried to attach to the release (needs contents: write), and a second run of a tag
    must not fail on the release that already exists."""
    release = _load(ROOT / ".github" / "workflows" / "release.yml")
    sbom = [step for step in release["jobs"]["publish-docker"]["steps"] if "anchore/sbom-action" in step.get("uses", "")]
    assert sbom and all(step["with"].get("upload-release-assets") is False for step in sbom)
    assert 'gh release view "$TAG"' in _scripts(release["jobs"]["github-release"])


WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def _uses(workflow: dict) -> list[str]:
    found = []
    for job in workflow["jobs"].values():
        if "uses" in job:
            found.append(job["uses"])
        found.extend(step["uses"] for step in job.get("steps", []) if "uses" in step)
    return found


def test_every_action_is_pinned_to_a_commit_with_its_version_beside_it():
    """V6.6.6 (#357): Scorecard Pinned-Dependencies. V6.6.7 (#365): no exception left (the SLSA generator, which refuses
    a SHA ref, gave way to the attestation's own bundle)."""
    for path in WORKFLOWS:
        text = path.read_text(encoding="utf-8")
        for ref in _uses(_load(path)):
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{path.name}: {ref} is not pinned by commit"
            assert re.search(re.escape(ref) + r" # v\d+\.\d+\.\d+", text), f"{path.name}: {ref} has no version comment"


def test_dockerfile_base_images_are_pinned_by_digest():
    for name in ("Dockerfile", "Dockerfile.lean"):
        text = (ROOT / name).read_text(encoding="utf-8")
        images = re.findall(r"^FROM (\S+)", text, re.M) + re.findall(r"^ARG LEAN_BASE_IMAGE=(\S+)", text, re.M)
        for image in images:
            if image.startswith("${"):
                continue
            assert re.search(r":[\w.-]+@sha256:[0-9a-f]{64}$", image), f"{name}: {image}"


def test_no_workflow_grants_a_write_permission_at_the_top_level():
    for path in WORKFLOWS:
        top = _load(path).get("permissions", {})
        if top == "read-all":
            continue
        assert not [scope for scope, level in top.items() if level == "write"], path.name


def test_pages_checks_out_main_and_uses_coverage_only_from_the_same_commit():
    """Scorecard Dangerous-Workflow: a workflow_run must not check out the triggering run's commit."""
    pages = _load(PAGES)
    checkout = next(step for step in pages["jobs"]["build"]["steps"] if "actions/checkout@" in step.get("uses", ""))
    assert "ref" not in checkout.get("with", {})
    download = next(step for step in pages["jobs"]["build"]["steps"] if "download-artifact@" in step.get("uses", ""))
    assert "workflow_run.head_sha == github.sha" in download["if"]


def test_every_release_carries_signed_assets_provenance_and_refreshes_the_scorecard():
    """V6.6.6 (#356): a release with no assets is invisible to Scorecard's Signed-Releases."""
    release = _load(RELEASE)
    jobs = release["jobs"]
    pypi = _scripts(jobs["publish-pypi"])
    assert "requirements/lock/tools.txt" in pypi and "python -m sigstore sign" in pypi and "release-assets/" in pypi
    assert "sigstore==" in (ROOT / "requirements" / "lock" / "tools.in").read_text(encoding="utf-8")
    sign_line = pypi.split("python -m sigstore sign", 1)[1].splitlines()[0]
    assert "dist/" not in sign_line, "never sign inside dist/: PyPI uploads all of it"
    attest = next(step for step in jobs["publish-pypi"]["steps"] if "attest-build-provenance@" in step.get("uses", ""))
    assert attest["id"] == "attest" and attest["with"]["subject-path"] == "dist/*"
    provenance = next(step for step in jobs["publish-pypi"]["steps"] if ".intoto.jsonl" in step.get("run", ""))
    assert provenance["env"]["BUNDLE"] == "${{ steps.attest.outputs.bundle-path }}" and 'jq -c . "$BUNDLE"' in provenance["run"]
    assert any(step.get("with", {}).get("name") == "release-assets" for step in jobs["publish-pypi"]["steps"])
    gh = jobs["github-release"]
    assert gh["needs"] == ["publish-pypi", "example-models"], "the release waits for the wheel and the example models (V6.6.10)"
    assert any(step.get("with", {}).get("name") == "release-assets" for step in gh["steps"] if "download-artifact@" in step.get("uses", ""))
    script = _scripts(gh)
    assert 'gh release create "$TAG" release-assets/*' in script and 'gh release upload "$TAG" release-assets/* --clobber' in script
    assert "provenance" not in jobs and "slsa-framework" not in RELEASE.read_text(encoding="utf-8")
    assert set(jobs["scorecard-refresh"]["needs"]) == {"publish-pypi", "github-release"}
    assert "gh workflow run scorecard.yml --ref main" in _scripts(jobs["scorecard-refresh"])


def test_a_dispatch_backfills_assets_and_publishes_nothing():
    release = _load(RELEASE)
    on = release.get(True) or release.get("on")
    assert on["workflow_dispatch"]["inputs"]["backfill_tag"]["required"] is True
    for name, job in release["jobs"].items():
        expected = "github.event_name == 'workflow_dispatch'" if name == "backfill-assets" else "github.event_name == 'push'"
        assert job["if"] == expected, name
    backfill = _scripts(release["jobs"]["backfill-assets"])
    assert "digests" in backfill and "sha256" in backfill, "PyPI's own bytes, checked against PyPI's digests"
    assert "python -m sigstore sign release-assets/*" in backfill and "--clobber" in backfill
    assert "python -m build" not in backfill, "a backfill attaches the published files, never a rebuild"
    # V6.6.7 (#365): the provenance recorded when the files were built, never a new attestation of files it did not build
    assert 'gh attestation download "../$file"' in backfill and "pypi.org/integrity/aether-quant/" in backfill
    assert "attest-build-provenance" not in str(release["jobs"]["backfill-assets"])
    assert release["jobs"]["backfill-assets"]["permissions"]["attestations"] == "read"


def test_fuzz_workflow_runs_every_target_read_only_from_the_hash_lock():
    """V6.6.7 (#363): Atheris over fuzz/targets.py; the Scorecard's Fuzzing check reads `import atheris`."""
    fuzz = _load(ROOT / ".github" / "workflows" / "fuzz.yml")
    on = fuzz.get(True) or fuzz.get("on")
    assert on["schedule"][0]["cron"] and "workflow_dispatch" in on and "fuzz/**" in on["push"]["paths"]
    assert fuzz["permissions"] == {"contents": "read"}
    job = fuzz["jobs"]["atheris"]
    assert job["timeout-minutes"] <= 30
    script = _scripts(job)
    assert "--require-hashes -r requirements/lock/fuzz.txt" in script and "fuzz/run_fuzz.py" in script and "-max_total_time=" in script
    import sys

    sys.path.insert(0, str(ROOT / "fuzz"))
    from targets import TARGETS

    assert set(job["strategy"]["matrix"]["target"]) == set(TARGETS)
    assert "${{ secrets." not in (ROOT / ".github" / "workflows" / "fuzz.yml").read_text(encoding="utf-8")


def test_gitleaks_allowlists_pip_hash_lines_and_nothing_wider():
    """V6.6.7.1: the first push failed secret-scan on two sha256 digests in requirements/lock/ that start with `eaaa`, which the
    case-insensitive square-access-token rule reads as a token. The allowlist is a line shape, not a path."""
    import tomllib

    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))["allowlist"]
    assert config["regexTarget"] == "line" and "paths" not in config, "a line shape only: a path would hide a real secret in that file"
    hash_pattern = re.compile(next(pattern for pattern in config["regexes"] if "hash=sha256" in pattern))
    lock_lines = [line for line in (ROOT / "requirements" / "lock" / "ci.txt").read_text(encoding="utf-8").splitlines() if "--hash=sha256:" in line]
    assert lock_lines and all(hash_pattern.search(line) for line in lock_lines)
    for credential in ("token = EAAA" + "x" * 60, 'api_key = "sk_live_' + "a1" * 12 + '"', "--hash=sha256:" + "e" * 63, "hash=sha256:" + "a" * 64):
        assert not hash_pattern.search(credential), credential
