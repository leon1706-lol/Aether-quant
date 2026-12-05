"""scripts/new_pc_setup.ps1: every install is pinned, no license is accepted on the owner's behalf, and on Windows it parses and reports."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "new_pc_setup.ps1"
TEXT = SCRIPT.read_text(encoding="utf-8")
WINDOWS = sys.platform == "win32"


def test_every_pip_install_is_pinned_by_hash_or_is_the_local_project():
    installs = [line.strip() for line in TEXT.splitlines() if re.search(r"-m pip install", line)]
    assert len(installs) == 4
    for line in installs:
        assert "--require-hashes -r requirements/lock/" in line or "--no-deps" in line, line
    assert any("requirements/lock/gpu.txt" in line for line in installs)


def test_the_script_never_accepts_a_license_for_the_owner():
    assert not re.search(r"--accept-(package|source)-agreements", TEXT.replace("# No agreement flags", ""))
    assert "winget install --id $Id -e" in TEXT and "does not" in TEXT.lower()


def test_the_python_version_defaults_to_the_one_the_locks_and_ci_use():
    default = re.search(r'\[string\]\$PythonVersion = "([\d.]+)"', TEXT).group(1)
    assert f'python-version: "{default}"' in (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f'python_version="{default}"' in (ROOT / "scripts" / "lock_requirements.py").read_text(encoding="utf-8")


def test_variables_before_a_colon_are_braced():
    assert not re.search(r'"[^"\n]*\$[A-Za-z_]+:', TEXT), 'PowerShell reads "$name:" as a drive-qualified variable: write ${name}:'


@pytest.mark.skipif(not WINDOWS, reason="PowerShell's parser is the Windows one")
def test_the_script_parses_and_its_check_reports_every_tool():
    parse = "$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($env:AQ_PS1,[ref]$null,[ref]$e); exit $e.Count"
    assert subprocess.run(["powershell", "-NoProfile", "-Command", parse], capture_output=True, timeout=120, check=False, env={**os.environ, "AQ_PS1": str(SCRIPT)}).returncode == 0
    done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), "-Check", "-WithBuildTools"], capture_output=True, text=True, timeout=240, check=False)
    assert done.returncode == 0 and "Report only" in done.stdout
    for item in ("winget", "git", "gh", "uv", "docker", "python 3.14", "NVIDIA driver", "WSL2", ".wslconfig memory", "power plan", "VS Build Tools"):
        assert item in done.stdout, item


@pytest.mark.skipif(not WINDOWS, reason="PowerShell is the Windows one")
def test_project_mode_needs_a_repo_path():
    done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), "-Project"], capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode != 0 and "-RepoPath" in (done.stdout + done.stderr)
