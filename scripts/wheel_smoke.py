"""Smoke-test an INSTALLED wheel of Aether Quant (V5.5.0, CI `wheel-smoke`).

Run it from OUTSIDE the repo checkout, in an environment where only the built
wheel is installed (not `pip install -e .`, which puts the whole repo root on
sys.path and hides every packaging gap):

    python -m build --wheel
    python -m venv /tmp/aq-wheel && /tmp/aq-wheel/bin/pip install dist/*.whl
    cd /tmp && /tmp/aq-wheel/bin/python /path/to/repo/scripts/wheel_smoke.py

It checks that
1. `aq_cli` resolves from site-packages, not from the working directory,
2. every module in every shipped package imports - a missing FIRST-PARTY
   module is a packaging bug (pyproject.toml `py-modules`/`packages`); a
   missing third-party dependency is reported but tolerated, since optional
   extras (ib_insync, yfinance, ...) are not part of the wheel's own contract,
3. every `aq <subcommand> --help` exits 0 in a fresh interpreter, which runs
   each command's lazy imports far enough to build its parser.

Exit code 0 = healthy, 1 = at least one packaging failure. Prints one line
per problem, so the CI log says exactly what to add to pyproject.toml.
"""

from __future__ import annotations

import importlib
import pkgutil
import subprocess
import sys
from pathlib import Path

# First-party roots shipped by pyproject.toml (kept in step by
# tests/test_packaging_modules.py, which fails when this drifts).
SHIPPED_PACKAGES = (
    "risk", "execution", "data_pipeline", "evaluation", "portfolio", "features", "audit", "inference",
    "analyzer", "monitoring", "topology", "liquidity", "experience", "aether_quant", "moe", "regime", "retraining", "notifications", "experts", "performance",
    "lab",
)
SHIPPED_MODULES = (
    "aq_cli", "aq_devtools", "aq_lab_cli", "aq_machine", "aq_testtools", "generate_backtest_report", "generate_evaluation_report", "json_safety", "performance_probe", "risk_controls",
)
FIRST_PARTY = set(SHIPPED_PACKAGES) | set(SHIPPED_MODULES) | {"main", "train", "risk_controls"}


def _iter_module_names() -> list[str]:
    names = list(SHIPPED_MODULES)
    for package_name in SHIPPED_PACKAGES:
        package = importlib.import_module(package_name)
        names.append(package_name)
        for info in pkgutil.walk_packages(package.__path__, prefix=f"{package_name}."):
            names.append(info.name)
    return names


def check_imports() -> tuple[list[str], list[str]]:
    failures: list[str] = []
    tolerated: list[str] = []
    for name in _iter_module_names():
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as error:
            missing_root = (error.name or "").split(".")[0]
            if missing_root in FIRST_PARTY:
                failures.append(f"{name}: missing first-party module {error.name!r} - add it to pyproject.toml")
            else:
                tolerated.append(f"{name}: optional third-party dependency {error.name!r} not installed")
        except Exception as error:
            failures.append(f"{name}: import raised {type(error).__name__}: {error}")
    return failures, tolerated


def subcommand_names() -> list[str]:
    import aq_cli

    parser = aq_cli.build_parser()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict) and choices:
            return sorted(choices)
    return []


def check_help(names: list[str]) -> list[str]:
    failures: list[str] = []
    for name in names:
        result = subprocess.run(
            [sys.executable, "-c", f"import sys, aq_cli; sys.argv = ['aq', {name!r}, '--help']; aq_cli.main()"],
            capture_output=True, text=True, timeout=120, check=False,
        )
        if result.returncode != 0:
            failures.append(f"aq {name} --help exited {result.returncode}: {(result.stderr or result.stdout).strip()[-300:]}")
    return failures


def check_library() -> list[str]:
    """V6.4.3: one real call per aether_quant module, from the installed wheel (package data included)."""
    failures: list[str] = []
    checks = {
        "audit": lambda m: m.verify_chain([]) == (True, None),
        "execution": lambda m: m.resolve_order_permission("observation", True, True, True)[0] is False,
        "portfolio": lambda m: m.apply_book_neutrality({}, sector_by_symbol={}, dollar_neutral=True, sector_neutral=True,
                                                       gross_exposure_cap=1.0, max_weight_per_name=0.1,
                                                       sector_max_net_weight=0.1)[0] == {},
        "risk": lambda m: m.cap_target_weight(0.1, 0.0, 1.0) == (0.1, False),
        "io": lambda m: m.sanitize_json_finite([float("nan")]) == [None],
        "formal": lambda m: len(m.targets()) == 39 and bool(m.load_cases("order_gate")["cases"]),
        "cycle": lambda m: m.update_generation_shares({"a": 1.0, "b": 0.0}, {"a": "active", "b": "ramping"}, {}, {}, m.GlidePolicy())["b"] == 0.3,
        "training": lambda m: m.purge_label_overlap(["train", "train", "validation"], 1) == ["train", "purged", "validation"],
        "regime": lambda m: callable(m.build_market_regime_vector),
        "topology": lambda m: callable(m.build_market_topology),
        "moe": lambda m: callable(m.build_gating_decision),
        "lab": lambda m: m.resolve("core")[0] == "ret_1" and m.half_life({1: 0.1, 5: 0.04}) is not None,
        "liquidity": lambda m: m.estimate_high_low_spread.__name__ == "estimate_high_low_spread",
        "analyzer": lambda m: bool(m.__all__),
        "performance": lambda m: bool(m.__all__),
        "experts": lambda m: bool(m.__all__),
        "retraining": lambda m: callable(m.evaluate_validation_gate),
        "notifications": lambda m: bool(m.__all__),
        "monitoring": lambda m: bool(m.__all__),
        "experience": lambda m: callable(m.compute_observation_summary),
        "data": lambda m: m.first_filings_annual({}, "Assets") == [],
        "research": lambda m: m.block_bootstrap_mean_ci([0.1, 0.2, 0.3], block=1, draws=20) is not None,
        "evaluation": lambda m: m.newey_west_t_stat([0.1, 0.2, 0.3], lags=1) != 0.0,
        "features": lambda m: m.cross_sectional_rank.__name__ == "cross_sectional_rank",
        "inference": lambda m: callable(m.run_exported_model),
        "sizing": lambda m: m.kelly_fraction(0.01, 0.04, fraction=1.0, cap=10.0) == 0.25,
        "neutrality": lambda m: abs(m.net_beta(m.beta_neutralize({"a": 1.0, "b": 0.5}, {"a": 1.0, "b": 2.0}), {"a": 1.0, "b": 2.0})) < 1e-12,
        "costs": lambda m: m.LinearCostModel(commission_bps=1.0, half_spread_bps=2.0).cost_bps(1e4) == 3.0,
        "overfitting": lambda m: m.haircut_sharpe(1.0, 2520, 1, method="bonferroni")["haircut"] < 1e-9,
        "backtest": lambda m: callable(m.backtest) and callable(m.simulate_target_weights),
        "signals": lambda m: callable(m.forward_rank_targets),
        "samples": lambda m: m.load_sample_prices().shape[1] == 11,
        "models": lambda m: [entry["name"] for entry in m.catalog()] == ["example-crypto-mlp", "example-crypto-seq"],
        "hello": lambda m: m.HELLO_RULE["id"] == "t3_crypto_trend_blend_x_eos",
    }
    for name, check in checks.items():
        try:
            if not check(importlib.import_module(f"aether_quant.{name}")):
                failures.append(f"aether_quant.{name}: smoke call returned an unexpected value")
        except Exception as error:
            failures.append(f"aether_quant.{name}: {type(error).__name__}: {error}")
    return failures


def main() -> int:
    import aq_cli

    location = Path(aq_cli.__file__).resolve()
    if "site-packages" not in location.parts and "dist-packages" not in location.parts:
        print(f"FAIL: aq_cli resolved from {location}, not an installed wheel - run this OUTSIDE the checkout.")
        return 1

    import_failures, tolerated = check_imports()
    import_failures += check_library()
    names = subcommand_names()
    help_failures = check_help(names) if names else ["no aq subcommands found on the parser"]

    for line in tolerated:
        print(f"note: {line}")
    for line in import_failures + help_failures:
        print(f"FAIL: {line}")
    print(
        f"wheel smoke: {len(import_failures)} import failure(s), {len(help_failures)} help failure(s) "
        f"across {len(names)} subcommands (installed at {location.parent})"
    )
    return 1 if (import_failures or help_failures) else 0


if __name__ == "__main__":
    sys.exit(main())
