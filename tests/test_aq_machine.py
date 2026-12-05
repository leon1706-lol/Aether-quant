"""aq_machine.py: hardware detection, `aq hardware`, `aq bench train` and `aq migrate`, each state tested through injected probes and a fake CUDA."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
import types
from pathlib import Path

import pytest

import aq_cli
import aq_devtools as dev
import aq_machine as machine
from retraining import train_bench

GPU = {"name": "NVIDIA GeForce RTX 5080", "vram_gb": 17.1, "driver": "580.1", "capability": "12.0"}
CUDA_TORCH = {"installed": True, "version": "2.15.0+cu132", "cuda_build": "13.2", "cuda_available": True, "arch_list": ["sm_90", "sm_120"], "device": GPU["name"], "capability": "12.0", "vram_gb": 17.1}
CPU = {"name": "AMD Ryzen 9 9950X3D", "logical": 32, "physical": 16}


def hardware(**changes):
    base = {"os": "Windows 11", "python": "3.14.0", "cpu": CPU, "ram_gb": 32.0, "gpu": GPU, "torch": CUDA_TORCH, "docker": {"present": True, "running": True, "memory_gb": 16.0}, "wslconfig": None,
            "profile": {"path": "p.json", "values": None, "error": None}, "test_workers": 16}
    return base | changes


def run_command(argv, capsys):
    args = aq_cli.build_parser().parse_args(argv)
    code = args.func(args)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AQ_COMPUTE_FILE", str(tmp_path / "compute.json"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------


class FakeCuda:
    def __init__(self, available=True):
        self.available = available

    def is_available(self):
        return self.available

    def get_arch_list(self):
        return ["sm_120"]

    def get_device_capability(self, index):
        return (12, 0)

    def get_device_name(self, index):
        return "RTX 5080"

    def get_device_properties(self, index):
        return types.SimpleNamespace(total_memory=17_100_000_000)


class FakeTorch:
    __version__ = "2.15.0+cu132"
    version = types.SimpleNamespace(cuda="13.2")

    def __init__(self, available=True):
        self.cuda = FakeCuda(available)


def test_torch_facts_with_and_without_a_device(monkeypatch):
    with_gpu = machine.torch_facts(FakeTorch())
    assert with_gpu["cuda_available"] and with_gpu["capability"] == "12.0" and with_gpu["vram_gb"] == 17.1 and with_gpu["device"] == "RTX 5080"
    without = machine.torch_facts(FakeTorch(available=False))
    assert without["cuda_available"] is False and "device" not in without
    assert machine.torch_facts()["installed"] is True
    monkeypatch.setitem(sys.modules, "torch", None)
    assert machine.torch_facts() == {"installed": False}


def test_cpu_facts_from_psutil_cim_or_a_guess():
    psutil = types.SimpleNamespace(cpu_count=lambda logical: 12 if not logical else 24)
    assert machine.cpu_facts(psutil_module=psutil)["physical"] == 12
    cim = lambda command, timeout=0: (0, "AMD Ryzen 9 9950X3D|16\n")  # noqa: E731
    facts = machine.cpu_facts(cim, windows=True)
    assert facts["name"] == "AMD Ryzen 9 9950X3D" and facts["physical"] == 16
    for output in ((1, ""), (0, "garbage"), (0, "name|notanumber")):
        facts = machine.cpu_facts(lambda command, timeout=0, output=output: output, windows=True)
        assert facts["physical"] == max(1, facts["logical"] // 2)
    assert machine.cpu_facts(windows=False)["physical"] >= 1
    assert machine.cpu_facts(psutil_module=types.SimpleNamespace(cpu_count=lambda logical: None), windows=False)["physical"] >= 1


def test_gpu_facts_parse_nvidia_smi():
    ok = lambda command, timeout=0: (0, "NVIDIA GeForce RTX 5080, 16303 MiB, 580.97, 12.0\n")  # noqa: E731
    assert machine.gpu_facts(ok) == {"name": "NVIDIA GeForce RTX 5080", "vram_gb": 17.1, "driver": "580.97", "capability": "12.0"}
    assert machine.gpu_facts(lambda command, timeout=0: (0, "a, 8 GB, 1, 8.9\n"))["vram_gb"] is None
    for output in ((127, ""), (0, ""), (0, "only,three,parts")):
        assert machine.gpu_facts(lambda command, timeout=0, output=output: output) is None


def test_docker_facts_absent_stopped_or_running():
    assert machine.docker_facts(lambda name: None) == {"present": False, "running": False, "memory_gb": None}
    found = lambda name: "docker"  # noqa: E731
    assert machine.docker_facts(found, lambda command, timeout=0: (0, "17179869184\n")) == {"present": True, "running": True, "memory_gb": 17.2}
    assert machine.docker_facts(found, lambda command, timeout=0: (1, "no daemon")) == {"present": True, "running": False, "memory_gb": None}
    assert machine.docker_facts(found, lambda command, timeout=0: (0, "weird"))["memory_gb"] is None


def test_default_probes_read_the_wslconfig(isolated_home):
    probes = machine.default_probes()
    assert probes["wslconfig"]() is None
    (isolated_home / ".wslconfig").write_text("[wsl2]\nmemory=16GB\n", encoding="utf-8")
    assert "memory=16GB" in probes["wslconfig"]()
    assert set(probes) == {"cpu", "gpu", "torch", "docker", "ram_gb", "wslconfig"}


@pytest.mark.parametrize(("cores", "ram", "expected"), [(16, 32.0, 16), (16, 12.0, 8), (2, 4.2, 2), (8, 1.0, 1), (4, None, 4)])
def test_recommended_workers_are_bounded_by_cores_and_memory(cores, ram, expected):
    assert machine.recommended_workers(cores, ram) == expected


def test_detect_hardware_uses_the_probes_and_reports_a_broken_profile(tmp_path):
    probes = {"cpu": lambda: CPU, "gpu": lambda: GPU, "torch": lambda: CUDA_TORCH, "docker": lambda: {"present": False}, "ram_gb": lambda: 31.84, "wslconfig": lambda: None}
    found = machine.detect_hardware(probes)
    assert found["ram_gb"] == 31.8 and found["test_workers"] == 16 and found["profile"]["values"] is None and found["profile"]["error"] is None
    (tmp_path / "compute.json").write_text('{not json', encoding="utf-8")
    assert machine.detect_hardware(probes)["profile"]["error"]
    (tmp_path / "compute.json").write_text('{"device": "cpu"}', encoding="utf-8")
    assert machine.detect_hardware(probes)["profile"]["values"] == {"device": "cpu"}


def test_the_class_follows_ram_and_a_usable_gpu():
    assert machine.hardware_class(hardware()) == "workstation"
    assert machine.hardware_class(hardware(ram_gb=4.0)) == "small"
    assert machine.hardware_class(hardware(ram_gb=16.0)) == "standard"
    assert machine.hardware_class(hardware(gpu=None)) == "standard"
    assert machine.hardware_class(hardware(torch={**CUDA_TORCH, "cuda_available": False})) == "standard"
    assert machine.hardware_class(hardware(ram_gb=None)) == "standard"


def test_hints_name_each_gap():
    assert machine.hardware_hints(hardware()) == []
    assert "torch is not installed" in machine.hardware_hints(hardware(torch={"installed": False}))[0]
    assert "CPU build" in machine.hardware_hints(hardware(torch={"installed": True, "cuda_build": None}))[0]
    assert "update the NVIDIA driver" in machine.hardware_hints(hardware(torch={**CUDA_TORCH, "cuda_available": False}))[0]
    assert "too old" in machine.hardware_hints(hardware(torch={**CUDA_TORCH, "arch_list": ["sm_90"]}))[0]
    assert machine.hardware_hints(hardware(torch={**CUDA_TORCH, "arch_list": ["compute_120"]})) == []
    assert "no NVIDIA GPU" in machine.hardware_hints(hardware(gpu=None))[0]
    assert "wslconfig" in machine.hardware_hints(hardware(docker={"present": True, "running": True, "memory_gb": 2.0}))[0]
    assert machine.hardware_hints(hardware(docker={"present": True, "running": True, "memory_gb": None})) == []
    assert machine.hardware_hints(hardware(profile={"path": "p", "values": None, "error": "bad profile"})) == ["bad profile"]


def test_render_covers_a_workstation_and_a_bare_machine():
    text = machine.render_hardware(hardware(profile={"path": "p.json", "values": {"device": "cuda"}, "error": None}))
    assert "class:   workstation" in text and "RTX 5080, 17.1 GB, driver 580.1, sm_120" in text and "running, 16.0 GB" in text and "{'device': 'cuda'}" in text
    bare = machine.render_hardware(hardware(gpu=None, torch={"installed": False}, docker={"present": False}, ram_gb=4.0))
    assert "gpu:     none" in bare and "not installed" in bare and "docker:  absent" in bare and "class:   small" in bare
    stopped = machine.render_hardware(hardware(torch={**CUDA_TORCH, "cuda_available": False}, docker={"present": True, "running": False, "memory_gb": None}))
    assert "no GPU visible" in stopped and "not running" in stopped


def test_hardware_show_prints_text_and_json(monkeypatch, capsys):
    monkeypatch.setattr(machine, "detect_hardware", lambda: hardware())
    code, out, _ = run_command(["hardware", "show"], capsys)
    assert code == 0 and "workstation" in out
    code, out, _ = run_command(["hardware", "show", "--json"], capsys)
    assert json.loads(out)["class"] == "workstation" and json.loads(out)["hints"] == []


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


class ProxyTorch:
    """The real torch with a fake `cuda`: the GPU checks run on a CPU alias."""

    def __init__(self, cuda):
        self.cuda = cuda

    def __getattr__(self, name):
        import torch

        return getattr(torch, name)


def fake_bench(ic_gap=0.0, error=False):
    def bench(configs, **kwargs):
        rows = [{"name": config.name, "ic": 0.4 + (ic_gap if index else 0.0), "rows_per_s": 100.0} for index, config in enumerate(configs)]
        if error:
            rows[-1] = {"name": rows[-1]["name"], "error": "RuntimeError: boom"}
        return rows

    return bench


def by_name(checks):
    return {check["name"]: check for check in checks}


GPU_CHECKS = ("cuda visible", "arch list", "matmul agreement")


def test_verify_cpu_only_skips_the_gpu_checks_and_passes():
    checks = by_name(machine.verify_hardware(cpu_only=True, quick=True))
    assert [checks[name]["status"] for name in GPU_CHECKS] == ["skip"] * 3
    assert {name: check["status"] for name, check in checks.items() if name not in GPU_CHECKS} == {
        "bf16 step": "ok", "training agreement": "ok", "torch.compile": "ok", "checkpoint portability": "ok"}


def test_verify_on_a_visible_gpu_runs_all_checks_on_the_alias_device():
    checks = by_name(machine.verify_hardware(torch_module=ProxyTorch(FakeCuda()), gpu_device="cpu", bench=fake_bench()))
    assert all(check["status"] == "ok" for check in checks.values()), checks
    assert "sm_120 in ['sm_120']" in checks["arch list"]["detail"] and "RTX 5080" in checks["cuda visible"]["detail"]
    assert "cuda-bf16" in checks["training agreement"]["detail"]


def test_verify_fails_on_no_device_a_missing_arch_a_large_ic_gap_or_a_broken_run():
    no_device = by_name(machine.verify_hardware(torch_module=ProxyTorch(FakeCuda(available=False)), bench=fake_bench()))
    assert no_device["cuda visible"]["status"] == "fail" and no_device["arch list"]["status"] == "skip" and no_device["matmul agreement"]["status"] == "skip"
    wrong_arch = FakeCuda()
    wrong_arch.get_arch_list = lambda: ["sm_90"]
    assert by_name(machine.verify_hardware(torch_module=ProxyTorch(wrong_arch), gpu_device="cpu", bench=fake_bench()))["arch list"]["status"] == "fail"
    assert by_name(machine.verify_hardware(cpu_only=True, bench=fake_bench(ic_gap=0.2)))["training agreement"]["status"] == "fail"
    broken = by_name(machine.verify_hardware(cpu_only=True, bench=fake_bench(error=True)))["training agreement"]
    assert broken["status"] == "fail" and "boom" in broken["detail"]


def test_verify_reports_a_broken_autocast_and_a_missing_torch(monkeypatch):
    class NoAutocast(ProxyTorch):
        def autocast(self, **kwargs):
            raise RuntimeError("no bf16 here")

    broken = by_name(machine.verify_hardware(cpu_only=True, torch_module=NoAutocast(FakeCuda()), bench=fake_bench()))
    assert broken["bf16 step"]["status"] == "fail" and "no bf16 here" in broken["bf16 step"]["detail"]
    monkeypatch.setitem(sys.modules, "torch", None)
    assert machine.verify_hardware() == [{"name": "torch", "status": "fail", "detail": "torch is not installed"}]


def test_verify_notes_a_compile_that_fell_back_and_a_checkpoint_that_differs(monkeypatch):
    import torch

    monkeypatch.setattr(torch, "compile", lambda model, **kwargs: (_ for _ in ()).throw(RuntimeError("no Triton")))
    assert "fallback" in by_name(machine.verify_hardware(cpu_only=True, bench=fake_bench()))["torch.compile"]["detail"]
    monkeypatch.setattr(torch, "allclose", lambda *args, **kwargs: False)
    assert by_name(machine.verify_hardware(cpu_only=True, bench=fake_bench()))["checkpoint portability"]["status"] == "fail"


def test_hardware_verify_writes_its_report_and_exits_by_the_result(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(machine, "detect_hardware", lambda: hardware())
    monkeypatch.setattr(machine, "verify_hardware", lambda **kwargs: [{"name": "x", "status": "ok", "detail": "fine"}])
    out = tmp_path / "report" / "v.json"
    code, text, _ = run_command(["hardware", "verify", "--cpu-only", "--out", str(out)], capsys)
    assert code == 0 and "PASSED" in text and json.loads(out.read_text(encoding="utf-8"))["passed"] is True
    monkeypatch.setattr(machine, "verify_hardware", lambda **kwargs: [{"name": "x", "status": "fail", "detail": "broken"}, {"name": "y", "status": "skip", "detail": "-"}])
    code, text, _ = run_command(["hardware", "verify", "--json"], capsys)
    assert code == 1 and json.loads(text)["passed"] is False
    assert (Path.home() / ".aq" / "hardware").is_dir()
    assert "[FAIL] x: broken" in machine.render_verify([{"name": "x", "status": "fail", "detail": "broken"}])


# ---------------------------------------------------------------------------
# profile
# ---------------------------------------------------------------------------


def test_profile_show_write_and_clear(tmp_path, monkeypatch, capsys):
    path = tmp_path / "compute.json"
    code, out, _ = run_command(["hardware", "profile"], capsys)
    assert code == 0 and "no profile" in out
    monkeypatch.setattr(machine, "detect_hardware", lambda: hardware())
    code, out, _ = run_command(["hardware", "profile", "--set", "workstation", "--dry-run"], capsys)
    assert code == 0 and "would write" in out and not path.exists()
    code, out, _ = run_command(["hardware", "profile", "--set", "workstation"], capsys)
    assert code == 0 and json.loads(path.read_text(encoding="utf-8"))["device"] == "cuda"
    code, out, _ = run_command(["hardware", "profile", "--json"], capsys)
    assert json.loads(out)["values"]["precision"] == "bf16"
    code, out, _ = run_command(["hardware", "profile", "--clear", "--dry-run"], capsys)
    assert code == 0 and "would clear" in out and path.exists()
    code, out, _ = run_command(["hardware", "profile", "--clear"], capsys)
    assert code == 0 and "removed" in out and not path.exists()
    code, out, _ = run_command(["hardware", "profile", "--set", "default"], capsys)
    assert code == 0 and "no profile at" in out


def test_profile_refuses_a_small_machine_without_yes_and_bad_combinations(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(machine, "detect_hardware", lambda: hardware(ram_gb=4.0))
    code, _, err = run_command(["hardware", "profile", "--set", "workstation"], capsys)
    assert code == 2 and "--yes" in err and not (tmp_path / "compute.json").exists()
    code, _, _ = run_command(["hardware", "profile", "--set", "workstation", "--yes"], capsys)
    assert code == 0 and (tmp_path / "compute.json").exists()
    code, _, err = run_command(["hardware", "profile", "--set", "workstation", "--clear"], capsys)
    assert code == 2 and "exclusive" in err
    (tmp_path / "compute.json").write_text("{not json", encoding="utf-8")
    code, _, err = run_command(["hardware", "profile"], capsys)
    assert code == 1 and "aq hardware profile:" in err


# ---------------------------------------------------------------------------
# aq bench train
# ---------------------------------------------------------------------------


def test_bench_train_runs_a_default_configuration_and_saves(capsys, isolated_home):
    code, out, err = run_command(["bench", "train", "--rows", "800", "--epochs", "1", "--save"], capsys)
    assert code == 0 and "rows/s" in out and "warm-up" in err
    saved = json.loads((isolated_home / ".aq" / "bench" / f"{socket.gethostname()}-train.json").read_text(encoding="utf-8"))
    assert saved["results"][0]["name"] == "default"
    code, out, _ = run_command(["bench", "train", "--rows", "800", "--epochs", "1", "--precision", "bf16", "--json"], capsys)
    assert json.loads(out)["results"][0]["name"] == "flags" and json.loads(out)["results"][0]["precision"] == "bf16"


def test_bench_train_matrix_uses_the_detected_cores_and_gpu(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(machine, "detect_hardware", lambda: hardware(torch={**CUDA_TORCH, "cuda_available": False}))
    monkeypatch.setattr(train_bench, "run_train_bench", lambda configs, **kwargs: seen.update(names=[config.name for config in configs]) or [{"name": "x", "error": "boom"}])
    code, out, _ = run_command(["bench", "train", "--matrix"], capsys)
    assert code == 1 and seen["names"] == ["cpu-fp32", "cpu-fp32-cores", "cpu-bf16"] and "FAILED" in out


def test_bench_train_rejects_an_invalid_combination(capsys):
    code, _, err = run_command(["bench", "train", "--precision", "fp16"], capsys)
    assert code == 2 and "aq bench train:" in err


# ---------------------------------------------------------------------------
# migrate
# ---------------------------------------------------------------------------


def git(repo, *argv):
    subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)


@pytest.fixture
def project(tmp_path, monkeypatch):
    # Windows' 260-character path limit: the real key is the whole path, so the fixtures use a short stand-in
    monkeypatch.setattr(machine, "claude_project_key", lambda path: "key-" + hashlib.sha1(str(Path(path).resolve()).encode()).hexdigest()[:8])
    repo = tmp_path / "old path" / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text("data/\n.av/\n.venv/\n.env\nstate/\n*.pyc\nml/cache/\n", encoding="utf-8")
    (repo / "main.py").write_text("print(1)\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    files = {"data/crypto/btc.csv": "a,b\n1,2\n", "data/spy.csv": "x\n", ".av/objects/ab": "vault", ".env": "KEY=secret", "state/live.json": "{}", ".venv/lib/x.py": "venv",
             "data/__pycache__/x.pyc": "pyc", "ml/cache/d.parquet": "cache"}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    (repo / "untracked.txt").write_text("u", encoding="utf-8")
    git(repo, "add", "untracked.txt")
    git(repo, "commit", "-q", "-m", "second")
    return repo


@pytest.fixture
def fake_home(tmp_path, project):
    home = tmp_path / "oldhome"
    memory = home / ".claude" / "projects" / machine.claude_project_key(project) / "memory"
    memory.mkdir(parents=True)
    forward = str(project).replace("\\", "/")
    (memory / "MEMORY.md").write_text(f"- repo at {project} and {forward}\n", encoding="utf-8")
    (memory / "note.txt").write_text(str(project), encoding="utf-8")
    (home / ".claude" / "plans").mkdir()
    (home / ".claude" / "plans" / "plan.md").write_text("plan", encoding="utf-8")
    (home / ".claude" / "projects" / "other-project").mkdir()
    (home / ".claude" / "projects" / "other-project" / "x.md").write_text("other", encoding="utf-8")
    (home / ".aq" / "bench").mkdir(parents=True)
    (home / ".aq" / "bench" / "host.json").write_text("{}", encoding="utf-8")
    (home / ".aq" / "hardware").mkdir()
    (home / ".aq" / "hardware" / "h.json").write_text("{}", encoding="utf-8")
    return home


def test_the_claude_project_key_matches_claude_codes_naming():
    assert machine.claude_project_key("C:/Users/Blackhead/Desktop/aether-quant/Aether-quant").endswith("Aether-quant")
    key = machine.claude_project_key(Path.cwd())
    assert key and all(c.isalnum() or c == "-" for c in key)


@pytest.mark.parametrize(("path", "secret"), [(".env", True), (".env.live", True), (".env.live.example", False), ("lean.live.json", True), ("lean.live.paper.json", True), ("accounts.json", True),
                                                ("state/live.json", True), ("secrets/db", True), ("deep/a.key", True), ("x.pem", True), ("ib_config.py", True), ("data/spy.csv", False),
                                                ("ml/x.json", False), ("my_config.local.py", True)])
def test_secrets_are_recognised_by_the_gitignore_patterns(path, secret):
    assert machine.is_secret(path) is secret


@pytest.mark.parametrize(("path", "excluded"), [(".venv/lib/x.py", True), ("a/__pycache__/x.pyc", True), ("ml/cache/d.parquet", True), ("x.pyd", True), ("aether_quant.egg-info/PKG", True),
                                                  ("build/lib/x", True), ("data/spy.csv", False), (".av/objects/a", False), ("ml/versions/m.json", False)])
def test_caches_and_environments_are_excluded(path, excluded):
    assert machine.is_excluded(path) is excluded


def test_remap_rewrites_both_slash_styles():
    text = "C:\\old\\repo and C:/old/repo and C:\\Users\\Old"
    assert machine.remap_text(text, {"C:\\old\\repo": "D:\\new", "C:\\Users\\Old": "C:\\Users\\New"}) == "D:\\new and D:/new and C:\\Users\\New"


def export(project, tmp_path, fake_home, **kwargs):
    return machine.export_transfer(project, tmp_path / "usb", home=fake_home, **kwargs)


def test_export_import_verify_round_trip(project, tmp_path, fake_home):
    (project / "main.py").write_text("print(2)\n", encoding="utf-8")
    with pytest.raises(machine.TransferError, match="uncommitted"):
        export(project, tmp_path, fake_home)
    git(project, "checkout", "-q", "--", "main.py")
    result = export(project, tmp_path, fake_home)
    assert result["secrets_skipped"] == [".env", "state/live.json"] and result["files"] > 0 and Path(result["bundle"]).is_file()
    manifest = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
    paths = {(entry["area"], entry["path"]) for entry in manifest["files"]}
    assert ("repo", "data/crypto/btc.csv") in paths and ("repo", ".av/objects/ab") in paths and ("aq_home", "bench/host.json") in paths
    assert not any(path.startswith((".venv", "ml/cache")) or "__pycache__" in path for _, path in paths) and ("repo", ".env") not in paths
    assert ("aq_home", "hardware/h.json") not in paths and not any(path.endswith("x.md") for _, path in paths) and ("claude", "plans/plan.md") in paths

    new_repo, new_home = tmp_path / "new" / "clone", tmp_path / "newhome"
    subprocess.run(["git", "clone", "-q", result["bundle"], str(new_repo)], check=True, capture_output=True)
    imported = machine.import_transfer(tmp_path / "usb", new_repo, home=new_home)
    assert imported["conflicts"] == [] and imported["written"] > 0 and Path(imported["report"]).is_file()
    assert (new_repo / "data" / "crypto" / "btc.csv").read_text(encoding="utf-8") == "a,b\n1,2\n" and (new_home / ".aq" / "bench" / "host.json").is_file()
    new_projects = new_home / ".claude" / "projects"
    new_key = machine.claude_project_key(new_repo)
    memory = (new_projects / new_key / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    assert str(new_repo.resolve()) in memory and "old path" not in memory
    assert (new_projects / machine.claude_project_key(project) / "memory" / "note.txt").is_file()
    assert (new_projects / new_key / "memory" / "note.txt").read_text(encoding="utf-8") == str(project)  # only .md files are rewritten
    assert (new_home / ".claude" / "plans" / "plan.md").is_file()
    verified = machine.verify_transfer(Path(result["manifest"]), new_repo)
    assert verified["ok"] and verified["checked"] > 0

    again = machine.import_transfer(tmp_path / "usb", new_repo, home=new_home)
    assert again["written"] == 0 and again["skipped"] == imported["targets"]  # a second import finds everything in place, the rewritten Claude files included
    (new_repo / "data" / "spy.csv").write_text("changed", encoding="utf-8")
    (new_repo / "data" / "crypto" / "btc.csv").unlink()
    after = machine.verify_transfer(Path(result["manifest"]), new_repo)
    assert after["different"] == ["data/spy.csv"] and after["missing"] == ["data/crypto/btc.csv"] and not after["ok"]
    with pytest.raises(machine.TransferError, match="--yes"):
        machine.import_transfer(tmp_path / "usb", new_repo, home=new_home)
    assert machine.import_transfer(tmp_path / "usb", new_repo, home=new_home, dry_run=True)["conflicts"]
    assert machine.import_transfer(tmp_path / "usb", new_repo, home=new_home, yes=True)["written"] >= 2
    assert machine.verify_transfer(Path(result["manifest"]), new_repo)["ok"]


def test_export_options_secrets_only_dry_run_and_free_space(project, tmp_path, fake_home):
    preview = export(project, tmp_path, fake_home, dry_run=True, include_secrets=True, include_claude=False, only=["data", ".env"])
    assert preview["dry_run"] and preview["bundle"] is None and not (tmp_path / "usb").exists() and preview["secrets_skipped"] == []
    assert preview["by_folder"]["repo:data"]["files"] == 2 and preview["by_folder"]["repo:.env"]["files"] == 1 and not any(name.startswith("claude") for name in preview["by_folder"])
    full = export(project, tmp_path, fake_home, include_secrets=True, only=["state"], include_claude=False)
    files = json.loads(Path(full["manifest"]).read_text(encoding="utf-8"))["files"]
    assert [entry["path"] for entry in files if entry["area"] == "repo"] == ["state/live.json"] and files[0]["secret"] is True
    with pytest.raises(machine.TransferError, match="GB free"):
        export(project, tmp_path / "other", fake_home, disk_usage=lambda path: types.SimpleNamespace(free=1))


def test_export_resumes_and_copies_changed_files_again(project, tmp_path, fake_home):
    first = export(project, tmp_path, fake_home, only=["data"], include_claude=False)
    target = tmp_path / "usb" / "aq-transfer" / "repo" / "data" / "spy.csv"
    stamp = target.stat().st_mtime_ns
    again = export(project, tmp_path, fake_home, only=["data"], include_claude=False)
    assert target.stat().st_mtime_ns == stamp and again["files"] == first["files"]
    (project / "data" / "spy.csv").write_text("y\n", encoding="utf-8")
    export(project, tmp_path, fake_home, only=["data"], include_claude=False)
    assert target.read_text(encoding="utf-8") == "y\n"


def test_export_logs_progress_every_500_files(project, tmp_path, fake_home):
    for index in range(501):
        (project / "data" / f"f{index}.csv").write_text(str(index), encoding="utf-8")
    logged: list[str] = []
    export(project, tmp_path, fake_home, only=["data"], include_claude=False, log=logged.append)
    assert logged == ["500/" + str(504)] or logged[0].startswith("500/")


def test_export_allow_dirty_git_failures_and_worktrees(project, tmp_path, fake_home):
    (project / "main.py").write_text("print(2)\n", encoding="utf-8")
    assert export(project, tmp_path, fake_home, dry_run=True, allow_dirty=True)["dry_run"]
    (project / "main.py").unlink()  # a file git lists as changed but that is gone
    assert export(project, tmp_path, fake_home, dry_run=True, allow_dirty=True)["files"] > 0
    (project / "main.py").write_text("print(2)\n", encoding="utf-8")
    git(project, "worktree", "add", "-q", str(tmp_path / "wt"), "-b", "side")
    assert "extra git worktrees" in export(project, tmp_path, fake_home, dry_run=True, allow_dirty=True)["warnings"][0]
    with pytest.raises(machine.TransferError, match="git status failed"):
        machine.export_transfer(tmp_path, tmp_path / "usb", home=fake_home)
    failing = lambda command, cwd=None, **kwargs: (0, "") if command[1] in ("status", "worktree") else (1, "bad")  # noqa: E731
    with pytest.raises(machine.TransferError, match="failed: bad"):
        machine.export_transfer(project, tmp_path / "usb", home=fake_home, run=failing, allow_dirty=True)
    git(project, "checkout", "-q", "--", "main.py")
    no_bundle = lambda command, cwd=None, **kwargs: (1, "no bundle") if command[1] == "bundle" else dev.run_capture(command, cwd=cwd)  # noqa: E731
    with pytest.raises(machine.TransferError, match="git bundle failed"):
        machine.export_transfer(project, tmp_path / "usb2", home=fake_home, run=no_bundle, only=["data"])


def test_import_stops_on_a_missing_or_corrupt_file_and_a_missing_manifest(project, tmp_path, fake_home):
    export(project, tmp_path, fake_home, only=["data"], include_claude=False)
    root = tmp_path / "usb" / "aq-transfer" / "repo" / "data"
    (root / "spy.csv").write_text("tampered", encoding="utf-8")
    (root / "crypto" / "btc.csv").unlink()
    new_repo = tmp_path / "target"
    with pytest.raises(machine.TransferError, match="2 file.*sha256") as error:
        machine.import_transfer(tmp_path / "usb", new_repo, home=tmp_path / "h")
    assert "corrupt: repo/data/spy.csv" in str(error.value) and "missing: repo/data/crypto/btc.csv" in str(error.value) and not new_repo.exists()
    with pytest.raises(machine.TransferError, match="no manifest.json"):
        machine.import_transfer(tmp_path / "empty", new_repo)


def test_sha256_copy_hashes_with_and_without_a_destination(tmp_path):
    source = tmp_path / "a.bin"
    source.write_bytes(b"abc" * 1000)
    expected = hashlib.sha256(b"abc" * 1000).hexdigest()
    assert machine.sha256_copy(source, None) == expected
    assert machine.sha256_copy(source, tmp_path / "deep" / "b.bin") == expected and (tmp_path / "deep" / "b.bin").read_bytes() == source.read_bytes()


def test_migrate_commands(project, tmp_path, fake_home, monkeypatch, capsys):
    monkeypatch.setattr(machine, "ROOT_DIR", project)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    usb = tmp_path / "usb"
    code, out, _ = run_command(["migrate", "export", "--dest", str(usb), "--dry-run", "--only", "data"], capsys)
    assert code == 0 and "would copy" in out and "repo:data" in out
    code, out, _ = run_command(["migrate", "export", "--dest", str(usb), "--no-claude", "--json"], capsys)
    manifest = json.loads(out)["manifest"]
    assert code == 0 and Path(manifest).is_file()
    code, out, _ = run_command(["migrate", "export", "--dest", str(usb)], capsys)
    assert code == 0 and "copied" in out and "copy by hand (secrets): .env" in out
    target = tmp_path / "target"
    code, out, _ = run_command(["migrate", "import", "--source", str(usb), "--repo", str(target), "--dry-run"], capsys)
    assert code == 0 and "would write" in out
    code, out, _ = run_command(["migrate", "import", "--source", str(usb), "--repo", str(target)], capsys)
    assert code == 0 and "next: aq migrate verify" in out
    code, out, _ = run_command(["migrate", "verify", "--manifest", manifest, "--repo", str(target)], capsys)
    assert code == 0 and "all identical" in out
    (target / "data" / "spy.csv").write_text("zz", encoding="utf-8")
    code, out, _ = run_command(["migrate", "verify", "--manifest", manifest, "--repo", str(target), "--json"], capsys)
    assert code == 1 and json.loads(out)["different"] == ["data/spy.csv"]
    code, out, _ = run_command(["migrate", "verify", "--manifest", manifest, "--repo", str(target)], capsys)
    assert code == 1 and "1 different" in out
    (target / "data" / "spy.csv").unlink()
    code, out, _ = run_command(["migrate", "verify", "--manifest", manifest, "--repo", str(target)], capsys)
    assert code == 1 and "1 missing" in out
    code, _, err = run_command(["migrate", "verify", "--manifest", str(tmp_path / "nope.json")], capsys)
    assert code == 1 and "aq migrate verify:" in err
    (target / "data" / "spy.csv").write_text("zz", encoding="utf-8")
    code, _, err = run_command(["migrate", "import", "--source", str(usb), "--repo", str(target)], capsys)
    assert code == 2 and "--yes" in err
    code, _, err = run_command(["migrate", "import", "--source", str(tmp_path / "none"), "--repo", str(target)], capsys)
    assert code == 1 and "no manifest.json" in err
    (project / "main.py").write_text("dirty\n", encoding="utf-8")
    code, _, err = run_command(["migrate", "export", "--dest", str(tmp_path / "usb3")], capsys)
    assert code == 1 and "uncommitted" in err


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def test_machine_checks_for_each_state():
    ok = by_name(machine.machine_checks(hardware()))
    assert [check["status"] for check in ok.values()] == ["ok"] * 4 and "RTX 5080" in ok["GPU"]["detail"] and "2.15.0" in ok["GPU"]["detail"]
    bare = by_name(machine.machine_checks(hardware(gpu=None, torch={"installed": False}, docker={"present": False}, ram_gb=4.0)))
    assert bare["GPU"]["status"] == "skip" and "Docker memory" not in bare and bare["compute profile"]["detail"].startswith("none")
    cpu_torch = by_name(machine.machine_checks(hardware(torch={"installed": True, "version": "2.15.0+cpu", "cuda_build": None, "cuda_available": False})))
    assert cpu_torch["GPU"]["status"] == "warn" and "CPU build" in cpu_torch["GPU"]["fix"]
    uninstalled = by_name(machine.machine_checks(hardware(torch={"installed": False})))
    assert uninstalled["GPU"]["status"] == "warn" and "; torch" not in uninstalled["GPU"]["detail"]
    low_docker = by_name(machine.machine_checks(hardware(docker={"present": True, "running": True, "memory_gb": 2.0})))
    assert low_docker["Docker memory"]["status"] == "warn"
    broken = by_name(machine.machine_checks(hardware(profile={"path": "p", "values": None, "error": "bad"})))
    assert broken["compute profile"]["status"] == "fail" and broken["compute profile"]["fix"] == "aq hardware profile --clear"
    configured = by_name(machine.machine_checks(hardware(profile={"path": "p", "values": {"device": "cuda"}, "error": None})))
    assert configured["compute profile"]["detail"] == "{'device': 'cuda'}"


def test_doctor_adds_the_machine_checks_and_the_worker_advice(tmp_path):
    probes = {"which": lambda name: f"/bin/{name}", "ram_gb": lambda: 32.0, "disk_free_gb": lambda root: 100.0, "tcp_open": lambda host, port: False, "run": lambda command, timeout=0: (0, ""),
              "hardware": lambda: hardware()}
    checks = by_name(dev.doctor_checks(tmp_path, probes))
    assert "GPU" in checks and "CPU" in checks and "aq test --workers N" in checks["RAM"]["detail"]
    del probes["hardware"]
    assert "GPU" not in by_name(dev.doctor_checks(tmp_path, probes))
    assert dev._hardware_probe()["cpu"]["physical"] >= 1
