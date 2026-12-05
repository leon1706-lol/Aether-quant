"""retraining/compute.py: the compute options, their precedence, and every CUDA branch against a fake torch (V6.7.3)."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import types
from dataclasses import replace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from retraining import compute
from retraining.compute import ComputeOptions


class FakeTensor:
    def __init__(self, floating=True, name="t"):
        self.floating, self.name, self.moved = floating, name, []

    def is_floating_point(self):
        return self.floating

    def float(self):
        return FakeTensor(True, self.name + ".f32")

    def to(self, device):
        self.moved.append(device)
        return self

    def cpu(self):
        self.moved.append("cpu")
        return self


class FakeScaler:
    def __init__(self, device_type):
        self.device_type, self.log = device_type, []

    def scale(self, loss):
        self.log.append("scale")
        return loss

    def step(self, optimizer):
        self.log.append("step")
        optimizer.step()

    def update(self):
        self.log.append("update")


class FakeTorch:
    __version__ = "9.9.9"
    bfloat16, float16 = "bfloat16", "float16"

    def __init__(self, cuda=True, cuda_version="13.2", interop_error=None):
        self.calls = []
        self.interop_error = interop_error
        self.version = types.SimpleNamespace(cuda=cuda_version)
        self.cuda = types.SimpleNamespace(is_available=lambda: cuda, get_device_name=lambda index: "Fake RTX", get_device_capability=lambda index: (12, 0),
                                          get_rng_state_all=lambda: ["state"], set_rng_state_all=lambda state: self.calls.append(("set_rng", state)))
        self.backends = types.SimpleNamespace(cuda=types.SimpleNamespace(matmul=types.SimpleNamespace(allow_tf32=None)),
                                              cudnn=types.SimpleNamespace(allow_tf32=None, benchmark=None))
        self.amp = types.SimpleNamespace(GradScaler=FakeScaler)

    def set_num_threads(self, count):
        self.calls.append(("threads", count))

    def set_num_interop_threads(self, count):
        if self.interop_error:
            raise self.interop_error
        self.calls.append(("interop", count))

    def set_float32_matmul_precision(self, mode):
        self.calls.append(("matmul", mode))

    def use_deterministic_algorithms(self, flag, warn_only=False):
        self.calls.append(("deterministic", flag, warn_only))

    @contextlib.contextmanager
    def autocast(self, device_type, dtype):
        self.calls.append(("autocast", device_type, dtype))
        yield

    @contextlib.contextmanager
    def no_grad(self):
        yield

    def load(self, path, map_location=None, weights_only=None):
        self.calls.append(("load", str(path), map_location, weights_only))
        return {"loaded": True}


@pytest.fixture(autouse=True)
def no_profile(monkeypatch, tmp_path):
    monkeypatch.setenv(compute.PROFILE_ENV, str(tmp_path / "none" / "compute.json"))


def parse(argv):
    parser = argparse.ArgumentParser()
    compute.add_compute_arguments(parser)
    return parser.parse_args(argv)


# --- options ---------------------------------------------------------------

def test_the_defaults_are_the_defaults_and_say_so():
    opts = ComputeOptions()
    assert opts.is_default() and opts.as_dict()["device"] == "cpu" and opts.source == "default"
    assert replace(opts, source="flags").is_default() and not replace(opts, precision="bf16").is_default()


def test_no_flag_means_none_given_and_every_flag_is_parsed():
    assert compute._given(parse([])) == {}
    args = parse(["--device", "auto", "--precision", "bf16", "--threads", "8", "--interop-threads", "2", "--workers", "4", "--pin-memory", "--compile",
                  "--cudnn-benchmark", "--deterministic", "--resident-data", "--dataset-cache"])
    assert compute._given(args) == {"device": "auto", "precision": "bf16", "threads": 8, "interop_threads": 2, "workers": 4, "pin_memory": True, "compile": "default",
                                    "cudnn_benchmark": True, "deterministic": True, "resident": True, "dataset_cache": True}
    assert parse(["--compile", "max-autotune"]).compile == "max-autotune"
    assert compute._given({"device": "cuda", "threads": None}) == {"device": "cuda"}


def test_flags_win_whole_the_profile_applies_alone_and_nothing_means_defaults(tmp_path):
    profile = tmp_path / "p.json"
    assert compute.options_from_args(parse([]), profile_file=profile).source == "default"
    compute.write_profile(compute.WORKSTATION_PROFILE, profile)
    from_profile = compute.options_from_args(parse([]), profile_file=profile)
    assert from_profile.device == "cuda" and from_profile.precision == "bf16" and from_profile.source == f"profile:{profile}"
    flags = compute.options_from_args(parse(["--device", "cpu"]), profile_file=profile)  # one flag: the profile is not read at all
    assert flags.device == "cpu" and flags.precision == "fp32" and not flags.resident and flags.source == "flags"


def test_the_profile_file_is_found_by_argument_environment_or_home(monkeypatch, tmp_path):
    assert compute.profile_path(tmp_path / "a.json") == tmp_path / "a.json"
    assert compute.profile_path() == tmp_path / "none" / "compute.json"
    monkeypatch.delenv(compute.PROFILE_ENV)
    assert compute.profile_path() == compute.DEFAULT_PROFILE_PATH


def test_a_bad_profile_names_its_file(tmp_path):
    bad_json, unknown, listing, folder = tmp_path / "a.json", tmp_path / "b.json", tmp_path / "c.json", tmp_path / "d.json"
    bad_json.write_text("{nope", encoding="utf-8")
    unknown.write_text(json.dumps({"turbo": True}), encoding="utf-8")
    listing.write_text("[1]", encoding="utf-8")
    folder.mkdir()
    for path, text in ((bad_json, "a.json"), (unknown, "unknown key"), (listing, "not an object"), (folder, "d.json")):
        with pytest.raises(ValueError, match=text):
            compute.read_profile(path)
    with pytest.raises(ValueError, match="compute profile"):
        compute.options_from_args({}, profile_file=bad_json)


def test_profiles_are_written_validated_and_cleared(tmp_path):
    target = tmp_path / "sub" / "compute.json"
    assert compute.write_profile({"device": "auto"}, target) == target and compute.read_profile(target) == {"device": "auto"}
    with pytest.raises(ValueError, match="unknown compute option"):
        compute.write_profile({"turbo": 1}, target)
    with pytest.raises(ValueError, match="needs --device cuda"):
        compute.write_profile({"device": "cpu", "precision": "fp16"}, target)
    assert compute.clear_profile(target) is True and compute.clear_profile(target) is False and compute.read_profile(target) is None


@pytest.mark.parametrize("change,message", [
    ({"device": "tpu"}, "unknown device"), ({"precision": "fp8"}, "unknown precision"), ({"compile": "yes"}, "unknown compile mode"),
    ({"threads": -1}, "--threads must be 0 or more"), ({"interop_threads": -2}, "--interop-threads"), ({"workers": -3}, "--workers"),
    ({"precision": "fp16"}, "--precision fp16 needs --device cuda"), ({"precision": "tf32"}, "--precision tf32"),
    ({"pin_memory": True}, "--pin-memory needs"), ({"cudnn_benchmark": True}, "--cudnn-benchmark needs"),
])
def test_a_combination_that_cannot_run_is_a_one_line_error(change, message):
    with pytest.raises(ValueError, match=message):
        compute.validate(replace(ComputeOptions(), **change))


def test_valid_combinations_pass():
    for opts in (ComputeOptions(precision="bf16"), ComputeOptions(device="cuda", precision="fp16", pin_memory=True, cudnn_benchmark=True), ComputeOptions(device="auto", precision="tf32")):
        assert compute.validate(opts) is opts


def test_a_memory_profile_switches_resident_data_and_the_cache_on():
    high = types.SimpleNamespace(resident=True, dataset_cache=True)
    plain = types.SimpleNamespace(resident=False, dataset_cache=False)
    assert compute.with_profile(ComputeOptions(), high).resident and compute.with_profile(ComputeOptions(), high).dataset_cache
    assert compute.with_profile(ComputeOptions(), plain) == ComputeOptions()
    assert compute.with_profile(ComputeOptions(resident=True), plain).resident
    assert compute.with_profile(ComputeOptions(source="flags"), high).source == "flags"
    assert compute.with_profile(ComputeOptions(), object()) == ComputeOptions()


def test_the_low_profile_drops_what_a_profile_file_asked_for_and_refuses_what_a_flag_asked_for():
    low = types.SimpleNamespace(name="low", resident=False, dataset_cache=False)
    from_file = ComputeOptions(resident=True, dataset_cache=True, source="profile:x")
    assert compute.with_profile(from_file, low) == replace(from_file, resident=False, dataset_cache=False)
    assert compute.with_profile(ComputeOptions(source="flags"), low) == ComputeOptions(source="flags")
    for flagged in (ComputeOptions(resident=True, source="flags"), ComputeOptions(dataset_cache=True, source="flags")):
        with pytest.raises(ValueError, match="need more memory than --memory-profile low"):
            compute.with_profile(flagged, low)


# --- argv, env, threads --------------------------------------------------------

def test_the_defaults_forward_no_flags_and_anything_else_forwards_every_option():
    assert compute.compute_argv(ComputeOptions()) == []
    argv = compute.compute_argv(ComputeOptions(device="cpu", source="flags"))
    assert argv[:2] == ["--device", "cpu"] and "--compile" in argv and argv[argv.index("--compile") + 1] == "off"
    assert "--pin-memory" not in argv


@settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(device=st.sampled_from(["cuda", "auto"]), precision=st.sampled_from(["fp32", "tf32", "bf16", "fp16"]), threads=st.integers(0, 64), workers=st.integers(0, 8),
       compile_mode=st.sampled_from(list(compute.COMPILE_MODES)), flags=st.tuples(*[st.booleans()] * 5))
def test_a_childs_flags_rebuild_the_parents_options(device, precision, threads, workers, compile_mode, flags):
    pin, bench, deterministic, resident, cache = flags
    opts = ComputeOptions(device=device, precision=precision, threads=threads, interop_threads=1, workers=workers, pin_memory=pin, compile=compile_mode, cudnn_benchmark=bench,
                          deterministic=deterministic, resident=resident, dataset_cache=cache, source="flags")
    rebuilt = compute.options_from_args(parse(compute.compute_argv(opts)))
    assert rebuilt == opts


def test_physical_cores_come_from_the_caller_psutil_or_half_the_logical_count(monkeypatch):
    assert compute.physical_cores(0) == 1 and compute.physical_cores(16) == 16
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(cpu_count=lambda logical: 12))
    assert compute.physical_cores() == 12
    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(cpu_count=lambda logical: None))
    monkeypatch.setattr(compute.os, "cpu_count", lambda: 32)
    assert compute.physical_cores() == 16
    monkeypatch.setitem(sys.modules, "psutil", None)
    monkeypatch.setattr(compute.os, "cpu_count", lambda: None)
    assert compute.physical_cores() == 1


def test_threads_are_the_flag_the_shared_cores_or_torchs_own():
    assert compute.effective_threads(ComputeOptions(threads=6), jobs=4, cores=16) == 6
    assert compute.effective_threads(ComputeOptions(), jobs=4, cores=16) == 4
    assert compute.effective_threads(ComputeOptions(), jobs=64, cores=16) == 1
    assert compute.effective_threads(ComputeOptions(), jobs=1, cores=16) == 0


def test_a_childs_environment_gets_thread_and_workspace_variables_only_when_asked():
    base = {"PATH": "x"}
    assert compute.compute_env(ComputeOptions(), base) == base and compute.compute_env(ComputeOptions(), base) is not base
    assert compute.compute_env(ComputeOptions(threads=8), base)["OMP_NUM_THREADS"] == "8"
    shared = compute.compute_env(ComputeOptions(), base, jobs=4, cores=16)
    assert shared["OMP_NUM_THREADS"] == shared["MKL_NUM_THREADS"] == "4"
    assert compute.compute_env(ComputeOptions(deterministic=True), base)["CUBLAS_WORKSPACE_CONFIG"] == ":4096:8"
    assert "PATH" in compute.compute_env(ComputeOptions())


# --- device and torch setup ------------------------------------------------------

def test_the_device_is_resolved_with_a_clear_error_when_cuda_is_missing(monkeypatch):
    assert compute.resolve_device(ComputeOptions()) == "cpu"
    assert compute.resolve_device(ComputeOptions(device="cuda"), FakeTorch(cuda=True)) == "cuda"
    assert compute.resolve_device(ComputeOptions(device="auto"), FakeTorch(cuda=True)) == "cuda"
    assert compute.resolve_device(ComputeOptions(device="auto"), FakeTorch(cuda=False)) == "cpu"
    with pytest.raises(RuntimeError, match=r"torch 9.9.9, built for CUDA none: a CPU build"):
        compute.resolve_device(ComputeOptions(device="cuda"), FakeTorch(cuda=False, cuda_version=None))
    with pytest.raises(RuntimeError, match="built for CUDA 13.2"):
        compute.resolve_device(ComputeOptions(device="cuda"), FakeTorch(cuda=False))
    import torch

    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)  # the real torch, whatever machine this runs on
    with pytest.raises(RuntimeError, match="sees no CUDA device"):
        compute.resolve_device(ComputeOptions(device="cuda"))


def test_the_default_options_touch_nothing():
    fake = FakeTorch()
    assert compute.apply_compute(ComputeOptions(), fake) == "cpu" and fake.calls == []


def test_a_gpu_run_sets_threads_precision_benchmark_and_logs_one_line():
    fake, lines = FakeTorch(), []
    opts = ComputeOptions(device="cuda", precision="tf32", threads=8, interop_threads=2, cudnn_benchmark=True, source="flags")
    assert compute.apply_compute(opts, fake, log=lines.append) == "cuda"
    assert ("threads", 8) in fake.calls and ("interop", 2) in fake.calls and ("matmul", "high") in fake.calls
    assert fake.backends.cuda.matmul.allow_tf32 is True and fake.backends.cudnn.allow_tf32 is True and fake.backends.cudnn.benchmark is True
    assert len(lines) == 1 and "Fake RTX" in lines[0] and "precision=tf32" in lines[0] and "source=flags" in lines[0]


def test_strict_fp32_on_the_gpu_turns_tf32_off_and_a_cpu_run_skips_cuda_settings():
    fake = FakeTorch()
    compute.apply_compute(ComputeOptions(device="cuda"), fake, log=lambda line: None)
    assert fake.backends.cuda.matmul.allow_tf32 is False and ("matmul", "highest") in fake.calls and fake.backends.cudnn.benchmark is False
    cpu = FakeTorch()
    assert compute.apply_compute(ComputeOptions(precision="bf16"), cpu, log=lambda line: None) == "cpu"
    assert cpu.backends.cuda.matmul.allow_tf32 is None and cpu.calls == []


def test_deterministic_runs_pin_the_workspace_and_cannot_benchmark(monkeypatch):
    monkeypatch.delenv("CUBLAS_WORKSPACE_CONFIG", raising=False)
    fake = FakeTorch()
    compute.apply_compute(ComputeOptions(device="cuda", deterministic=True, cudnn_benchmark=True), fake, log=lambda line: None)
    assert ("deterministic", True, True) in fake.calls and compute.os.environ["CUBLAS_WORKSPACE_CONFIG"] == ":4096:8" and fake.backends.cudnn.benchmark is False
    monkeypatch.delenv("CUBLAS_WORKSPACE_CONFIG")


def test_threads_are_shared_among_parallel_jobs_and_a_late_interop_setting_is_only_logged():
    fake, lines = FakeTorch(interop_error=RuntimeError("already started")), []
    compute.apply_compute(ComputeOptions(precision="bf16", interop_threads=3), fake, jobs=2, log=lines.append)
    assert any(call[0] == "threads" for call in fake.calls) and any("not applied (already started)" in line for line in lines)


# --- mixed precision ---------------------------------------------------------------

def test_the_default_precision_is_inert():
    amp = compute.Amp(ComputeOptions(), "cpu")
    assert amp.enabled is False and amp.scaler is None
    assert amp.forward(lambda value: value * 2, 4) == 8
    loss, optimizer = types.SimpleNamespace(backward=lambda: log.append("backward")), types.SimpleNamespace(step=lambda: log.append("step"))
    log: list[str] = []
    amp.backward_and_step(optimizer, loss)
    assert log == ["backward", "step"]


def test_bf16_autocasts_and_returns_float32_outputs():
    fake = FakeTorch()
    amp = compute.Amp(ComputeOptions(device="cuda", precision="bf16"), "cuda", torch_module=fake)
    out = amp.forward(lambda tensor: {"a": FakeTensor(True, "a"), "b": [FakeTensor(False, "b")], "c": 3}, FakeTensor())
    assert amp.enabled and amp.scaler is None and ("autocast", "cuda", "bfloat16") in fake.calls
    assert out["a"].name == "a.f32" and out["b"][0].name == "b" and out["c"] == 3
    assert amp.forward(lambda tensor: tensor, FakeTensor(name="x")).name == "x.f32"
    assert compute.Amp(ComputeOptions(precision="bf16"), "cpu", torch_module=fake).device_type == "cpu"


def test_fp16_scales_the_loss_and_steps_through_the_scaler():
    fake = FakeTorch()
    amp = compute.Amp(ComputeOptions(device="cuda", precision="fp16"), "cuda", torch_module=fake)
    log: list[str] = []
    loss, optimizer = types.SimpleNamespace(backward=lambda: log.append("backward")), types.SimpleNamespace(step=lambda: log.append("optimizer"))
    amp.backward_and_step(optimizer, loss)
    assert isinstance(amp.scaler, FakeScaler) and amp.scaler.device_type == "cuda" and amp.scaler.log == ["scale", "step", "update"] and log == ["backward", "optimizer"]


def test_fp16_refuses_sam_which_needs_two_steps_a_scaler_cannot_make():
    sam = types.SimpleNamespace(first_step=lambda: None)
    with pytest.raises(ValueError, match="SAM"):
        compute.Amp(ComputeOptions(device="cuda", precision="fp16"), "cuda", optimizer=sam, torch_module=FakeTorch())
    compute.Amp(ComputeOptions(device="cuda", precision="fp16"), "cuda", optimizer=types.SimpleNamespace(), torch_module=FakeTorch())


def test_real_bf16_autocast_on_the_cpu_trains_a_layer_and_returns_float32():
    import torch

    layer = torch.nn.Linear(4, 2)
    amp = compute.Amp(ComputeOptions(precision="bf16"), "cpu")
    optimizer = torch.optim.SGD(layer.parameters(), lr=0.1)
    out = amp.forward(layer, torch.ones(3, 4))
    assert out.dtype == torch.float32
    out.sum().backward()
    optimizer.step()
    assert all(torch.isfinite(p).all() for p in layer.parameters())


def test_the_real_gradient_scaler_steps_a_lookahead_wrapper_on_the_cpu():
    import torch

    from lab.training_utils import Lookahead

    layer = torch.nn.Linear(3, 1)
    lookahead = Lookahead(torch.optim.SGD(layer.parameters(), lr=0.1), k=1)
    amp = compute.Amp(ComputeOptions(precision="fp16"), "cpu")  # a CPU scaler: the wrapper only has to expose param_groups and step
    before = layer.weight.detach().clone()
    lookahead.zero_grad()
    loss = layer(torch.ones(2, 3)).sum()
    amp.backward_and_step(lookahead, loss)
    assert not torch.equal(before, layer.weight.detach())


# --- compile -------------------------------------------------------------------------

def test_compile_is_off_by_default_and_succeeds_when_the_warm_up_runs():
    model = object()
    assert compute.maybe_compile(model, ComputeOptions(), sample_inputs=()) == (model, "off")
    seen = []
    wrapped = lambda *inputs: seen.append(inputs)  # noqa: E731
    out, status = compute.maybe_compile(model, ComputeOptions(compile="reduce-overhead"), sample_inputs=(1, 2), torch_module=FakeTorch(),
                                        compile_fn=lambda m, mode: (seen.append(mode), wrapped)[1])
    assert out is wrapped and status == "compiled" and seen == ["reduce-overhead", (1, 2)]
    compute.maybe_compile(model, ComputeOptions(compile="default"), sample_inputs=(), torch_module=FakeTorch(), compile_fn=lambda m, mode: (seen.append(mode), wrapped)[1])
    assert seen[-2] is None


def test_a_failed_compile_falls_back_to_eager_and_names_triton():
    model, lines = object(), []

    def broken(model_, mode):
        raise RuntimeError("Cannot find a working triton installation")

    out, status = compute.maybe_compile(model, ComputeOptions(compile="default"), sample_inputs=(), torch_module=FakeTorch(), compile_fn=broken, log=lines.append)
    assert out is model and status.startswith("fallback: RuntimeError") and "Triton" in lines[0]

    def fails_at_the_first_forward(model_, mode):
        def run(*inputs):
            raise ValueError("boom")
        return run

    out, status = compute.maybe_compile(model, ComputeOptions(compile="default"), sample_inputs=(), torch_module=FakeTorch(), compile_fn=fails_at_the_first_forward, log=lines.append)
    assert out is model and "ValueError: boom" in status and "Triton" not in lines[1]


def test_the_default_compile_function_is_torchs_own():
    fake = FakeTorch()
    fake.compile = lambda model, mode=None: lambda *inputs: None
    assert compute.maybe_compile(object(), ComputeOptions(compile="default"), sample_inputs=(), torch_module=fake)[1] == "compiled"


# --- data placement ----------------------------------------------------------------------

def test_loader_arguments_are_empty_unless_asked():
    assert compute.loader_kwargs(ComputeOptions(), "cpu") == {}
    assert compute.loader_kwargs(ComputeOptions(workers=4), "cpu") == {"num_workers": 4, "persistent_workers": True}
    assert compute.loader_kwargs(ComputeOptions(pin_memory=True), "cpu") == {}
    assert compute.loader_kwargs(ComputeOptions(device="cuda", pin_memory=True, workers=2), "cuda") == {"num_workers": 2, "persistent_workers": True, "pin_memory": True}


def test_resident_data_moves_to_the_device_and_nothing_moves_otherwise():
    tensor = FakeTensor()
    assert compute.place(tensor, ComputeOptions(), "cuda") is tensor and tensor.moved == []
    assert compute.place(tensor, ComputeOptions(resident=True), "cpu") is tensor and tensor.moved == []
    assert compute.place(tensor, ComputeOptions(resident=True), "cuda") is tensor and tensor.moved == ["cuda"]
    moved = compute.place({"x": FakeTensor()}, ComputeOptions(resident=True), "cuda")
    assert moved["x"].moved == ["cuda"]


def test_to_cpu_moves_modules_tensors_and_containers():
    a, b, c = FakeTensor(), FakeTensor(), FakeTensor()
    assert compute.to_cpu(a) is a and a.moved == ["cpu"]
    out = compute.to_cpu({"k": b}, [c], (7,), 5)
    assert out[0]["k"] is b and out[1][0] is c and out[2] == (7,) and out[3] == 5 and b.moved == c.moved == ["cpu"]


def test_checkpoints_load_onto_the_requested_device_and_rng_state_round_trips():
    fake = FakeTorch()
    assert compute.load_checkpoint("a.pt", fake) == {"loaded": True} and ("load", "a.pt", "cpu", False) in fake.calls
    assert compute.rng_snapshot("cpu", fake) is None and compute.rng_snapshot("cuda", fake) == ["state"]
    compute.restore_rng_snapshot(None, "cuda", fake)
    compute.restore_rng_snapshot(["s"], "cpu", fake)
    assert not any(call[0] == "set_rng" for call in fake.calls)
    compute.restore_rng_snapshot(["s"], "cuda", fake)
    assert ("set_rng", ["s"]) in fake.calls


def test_a_real_checkpoint_round_trips_through_the_helper(tmp_path):
    import torch

    torch.save({"w": torch.arange(3.0)}, tmp_path / "c.pt")
    assert torch.equal(compute.load_checkpoint(tmp_path / "c.pt")["w"], torch.arange(3.0))


def test_the_metrics_record_is_absent_for_defaults_and_names_the_hardware_otherwise():
    assert compute.compute_record(ComputeOptions(), "cpu", torch_module=FakeTorch()) is None
    gpu = compute.compute_record(ComputeOptions(device="cuda", precision="bf16", source="flags"), "cuda", compile_status="compiled", torch_module=FakeTorch())
    assert gpu["resolved_device"] == "cuda" and gpu["gpu"] == "Fake RTX" and gpu["capability"] == "12.0" and gpu["cuda"] == "13.2" and gpu["compile_status"] == "compiled"
    cpu = compute.compute_record(ComputeOptions(precision="bf16", source="flags"), "cpu", torch_module=FakeTorch())
    assert cpu["gpu"] is None and cpu["capability"] is None and cpu["torch"] == "9.9.9"
    real = compute.compute_record(ComputeOptions(precision="bf16", source="flags"), "cpu")
    assert real["resolved_device"] == "cpu" and real["torch"]
