"""lab/training_utils.py: seeding, the device, early stopping and whole-date batches. (The trainers' deeper cases live in
test_train_optimizer_and_swa.py, test_train_threshold_and_early_stop.py and test_train_cross_sectional_batching.py.)"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

torch = pytest.importorskip("torch")

from lab import training_utils as tu  # noqa: E402


def test_the_device_is_cpu_unless_cuda_is_there_and_asked_for(monkeypatch):
    monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
    assert tu.select_device("cpu") == "cpu" and tu.select_device("auto") == "cpu"
    with pytest.raises(RuntimeError, match="no CUDA device"):
        tu.select_device("cuda")
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    assert tu.select_device("auto") == "cuda" and tu.select_device("cuda") == "cuda" and tu.select_device("cpu") == "cpu"


def test_an_unknown_device_is_an_error_not_a_silent_cpu():
    with pytest.raises(ValueError, match="unknown device 'tpu'"):
        tu.select_device("tpu")


def test_a_scaled_step_goes_through_the_amp_scaler_and_a_plain_one_does_not():
    layer = torch.nn.Linear(2, 1)
    optimizer = torch.optim.SGD(layer.parameters(), lr=0.1)
    seen = []
    amp = type("FakeAmp", (), {"scaler": object(), "backward_and_step": lambda self, opt, loss: (seen.append("scaled"), loss.backward(), opt.step())})()
    loss = tu.optimizer_step(optimizer, lambda: layer(torch.ones(1, 2)).sum(), amp)
    assert seen == ["scaled"] and not loss.requires_grad
    inert = type("Inert", (), {"scaler": None})()
    tu.optimizer_step(optimizer, lambda: layer(torch.ones(1, 2)).sum(), inert)
    assert seen == ["scaled"], "no scaler: the ordinary backward and step"


def test_seeding_repeats_and_batches_hold_whole_dates():
    tu.set_seed(3)
    first = torch.rand(2)
    tu.set_seed(3)
    assert torch.equal(first, torch.rand(2))
    dates = np.array(["a", "a", "b", "b", "c"])
    batches = tu.build_cross_sectional_date_batches(dates, batch_dates=1, min_group_size=2, shuffle=False, seed=0)
    assert [sorted(set(dates[batch])) for batch in batches] == [["a"], ["b"]], "a date with one name is dropped"
    assert tu.build_date_group_ids(np.array(["x", "x", "y"])).tolist() == [0, 0, 1]
    assert tu.smoothed_metric([{"ic": 0.1}, {"ic": None}, {"ic": 0.3}], "ic", 2) == pytest.approx(0.2) and tu.smoothed_metric([], "ic", 1) is None
    assert tu.is_new_best_epoch(0.2, 0.1, 5) and not tu.is_new_best_epoch(0.2, 0.1, 1)


# V6.7.2: the new optimizers, the optimizer step, the early-stop monitor and SWA around the best epoch


def _quadratic(seed: int = 0):
    torch.manual_seed(seed)
    model = torch.nn.Linear(3, 1)
    features, target = torch.randn(16, 3), torch.randn(16, 1)
    return model, lambda: ((model(features) - target) ** 2).mean()


@pytest.mark.parametrize("name", ["radam", "radam_lookahead", "sam_adamw"])
def test_each_new_optimizer_lowers_a_quadratic_and_round_trips_its_state(name):
    model, loss = _quadratic()
    optimizer = tu.build_optimizer(model, {"optimizer": name, "learning_rate": 0.05, "lookahead_k": 2})
    first = float(loss())
    for _ in range(30):
        tu.optimizer_step(optimizer, loss)
    assert float(loss()) < first
    state = optimizer.state_dict()
    twin, _ = _quadratic()
    fresh = tu.build_optimizer(twin, {"optimizer": name, "learning_rate": 0.05, "lookahead_k": 2})
    fresh.load_state_dict(state)
    assert getattr(fresh, "base_optimizer", fresh).state_dict()["param_groups"][0]["lr"] == 0.05


def test_the_wrappers_check_their_settings_and_types():
    model, _ = _quadratic()
    assert isinstance(tu.build_optimizer(model, {"optimizer": "radam"}), torch.optim.RAdam)
    lookahead = tu.build_optimizer(model, {"optimizer": "radam_lookahead", "lookahead_k": 3, "lookahead_alpha": 0.25})
    assert isinstance(lookahead, tu.Lookahead) and (lookahead.k, lookahead.alpha) == (3, 0.25) and lookahead.param_groups is lookahead.base_optimizer.param_groups
    sam = tu.build_optimizer(model, {"optimizer": "sam_adamw", "sam_rho": 0.1})
    assert isinstance(sam, tu.SAM) and sam.rho == 0.1 and isinstance(sam.base_optimizer, torch.optim.AdamW)
    assert sam.param_groups is sam.base_optimizer.param_groups
    with pytest.raises(ValueError, match="rho > 0"):
        tu.SAM(torch.optim.SGD(model.parameters(), lr=0.1), rho=0.0)
    with pytest.raises(ValueError, match="k >= 1"):
        tu.Lookahead(torch.optim.SGD(model.parameters(), lr=0.1), k=0)
    sam.first_step()
    assert sam._perturbation == {}, "no gradient yet: nothing moves"


def test_lookahead_pulls_the_fast_weights_back_every_k_steps():
    model = torch.nn.Linear(1, 1, bias=False)
    torch.nn.init.zeros_(model.weight)
    optimizer = tu.Lookahead(torch.optim.SGD(model.parameters(), lr=1.0), k=2, alpha=0.5)
    for _ in range(2):
        optimizer.zero_grad()
        (-model.weight.sum()).backward()
        optimizer.step()
    assert float(model.weight) == pytest.approx(1.0), "fast went to 2, the slow weight moved half way (0 -> 1) and fast restarted there"


def test_sam_steps_from_the_original_weights_with_the_perturbed_gradient():
    model = torch.nn.Linear(1, 1, bias=False)
    torch.nn.init.constant_(model.weight, 1.0)
    optimizer = tu.SAM(torch.optim.SGD(model.parameters(), lr=0.1), rho=0.5)
    tu.optimizer_step(optimizer, lambda: (model.weight ** 2).sum())
    assert float(model.weight) == pytest.approx(1.0 - 0.1 * 2 * 1.5), "the gradient is taken at w + rho = 1.5, the step starts from w = 1"


def test_the_scheduler_acts_on_a_wrapped_optimizers_base():
    model, _ = _quadratic()
    sam = tu.build_optimizer(model, {"optimizer": "sam_adamw", "learning_rate": 0.01})
    scheduler = tu.build_lr_scheduler(sam, {"lr_schedule": "cosine", "lr_min_factor": 0.1}, max_epochs=2)
    assert scheduler.optimizer is sam.base_optimizer


def test_the_early_stop_heads_key_and_its_composite():
    assert tu.early_stop_heads({}) == ["rank_20d"] and tu.early_stop_heads({"early_stop_head": "rank_5d"}) == ["rank_5d"]
    assert tu.early_stop_heads({"early_stop_heads": ["rank_20d", "rank_5d"]}) == ["rank_20d", "rank_5d"]
    assert tu.monitored_metric_key(["rank_20d"], "rank_ic") == "validation_rank_20d_mean_ic"
    assert tu.monitored_metric_key(["rank_20d", "rank_5d"], "rank_ic_non_overlapping") == "validation_rank_20d+rank_5d_non_overlapping_mean_ic"
    assert tu.composite_head_metric({"a": {"mean_ic": 0.1}, "b": {"mean_ic": 0.3}}, ["a", "b"]) == pytest.approx(0.2)
    assert tu.composite_head_metric({"a": {"mean_ic": 0.1}}, ["a", "b"]) is None
    assert tu.composite_head_metric({"a": {"mean_ic": float("nan")}}, ["a"]) is None and tu.composite_head_metric({}, []) is None


def test_the_neighbourhood_average_and_its_window():
    states = {epoch: {"w": torch.tensor([float(epoch)]), "n": torch.tensor(epoch)} for epoch in range(1, 8)}
    averaged, epochs = tu.neighbourhood_average(states, 4, 2)
    assert epochs == [2, 3, 4, 5, 6] and float(averaged["w"]) == pytest.approx(4.0) and int(averaged["n"]) == 4, "an integer buffer keeps the best epoch's"
    with pytest.raises(ValueError, match="no stored state"):
        tu.neighbourhood_average(states, 9, 1)
    window = tu.EpochStateWindow(1)
    assert window.average() == (None, [])
    for epoch, best in [(1, True), (2, False), (3, True), (4, False), (5, False)]:
        window.observe(epoch, {"w": torch.tensor([float(epoch)])}, is_best=best)
    averaged, epochs = window.average()
    assert window.best_epoch == 3 and epochs == [2, 3, 4] and float(averaged["w"]) == pytest.approx(3.0), "epoch 5 is past the half width"
    restored = tu.EpochStateWindow.from_state(window.to_state(), 1)
    assert restored.average()[1] == [2, 3, 4] and tu.EpochStateWindow.from_state(None, 2).best_epoch is None


def _rank_ic(outputs, targets, dates, *, non_overlapping_stride=1):
    return {"mean_ic": float(outputs.mean()) / non_overlapping_stride, "ic_values": [float(value) for value in outputs[::non_overlapping_stride]]}


def test_the_early_stop_monitor_records_smooths_and_logs(tmp_path):
    specs = {"rank_20d": ("t", "rank", 20), "rank_5d": ("t5", "rank", 5)}
    heads = {"rank_20d": {"enabled": True}, "rank_5d": {"enabled": True}}
    monitor = tu.EarlyStopMonitor({"early_stop_metric": "rank_ic", "early_stop_heads": ["rank_20d", "rank_5d"], "early_stop_smoothing_epochs": 2,
                                   "log_epoch_daily_ic": True}, specs, heads, _rank_ic)
    assert monitor.active and monitor.key == "validation_rank_20d+rank_5d_mean_ic"
    history: list[dict] = []
    for epoch, value in [(1, 0.2), (2, 0.4)]:
        entry = {"epoch": epoch}
        outputs = {"rank_20d": torch.full((4,), value), "rank_5d": torch.full((4,), value)}
        monitor.record(epoch, entry, outputs, outputs, None)
        history.append(entry)
    assert history[1]["validation_rank_20d_mean_ic"] == pytest.approx(0.4) and monitor.candidate(history, 9.0) == pytest.approx(0.3)
    assert monitor.raw_value(history, 2) == pytest.approx(0.4) and monitor.raw_value(history, 7) is None
    monitor.write_daily(tmp_path / "daily.csv")
    assert len(pd.read_csv(tmp_path / "daily.csv")) == 16
    strided = tu.EarlyStopMonitor({"early_stop_metric": "rank_ic_non_overlapping", "log_epoch_daily_ic": True}, specs, heads, _rank_ic)
    entry = {}
    strided.record(1, entry, {"rank_20d": torch.ones(40)}, {"rank_20d": torch.ones(40)}, None)
    assert entry == {"validation_rank_20d_non_overlapping_mean_ic": pytest.approx(0.05)} and len(strided.daily_rows[0]["ic_values"]) == 40
    nan_monitor = tu.EarlyStopMonitor({"early_stop_metric": "rank_ic"}, specs, heads, lambda *a, **k: {"mean_ic": float("nan"), "ic_values": []})
    entry = {}
    nan_monitor.record(1, entry, {"rank_20d": torch.ones(2)}, {"rank_20d": torch.ones(2)}, None)
    assert list(entry) == ["validation_rank_20d_mean_ic"] or "validation_rank_20d_mean_ic" in entry
    assert nan_monitor.candidate([{}], 0.5) == -0.5
    off = tu.EarlyStopMonitor({"early_stop_metric": "validation_loss"}, specs, heads, _rank_ic)
    entry = {}
    off.record(1, entry, {}, {}, None)
    assert entry == {} and off.candidate([], 0.25) == -0.25 and not off.active
    off.write_daily(tmp_path / "nothing.csv")
    assert not (tmp_path / "nothing.csv").exists()
    assert not tu.EarlyStopMonitor({}, specs, {"rank_20d": {"enabled": False}}, _rank_ic).active


def test_the_swa_controller_in_each_mode():
    def model_state(value):
        return {"w": torch.tensor([float(value)])}

    with pytest.raises(ValueError, match="unknown swa.mode"):
        tu.SwaController({"swa": {"enabled": True, "mode": "tail"}}, 10)
    off = tu.SwaController({}, 10)
    off.observe(1, model_state(1), is_best=True)
    assert off.finalize({"w": 5}, None, None) == ({"w": 5}, {"enabled": False, "epochs_averaged": 0})
    fixed = tu.SwaController({"swa": {"enabled": True, "start_epoch_fraction": 0.5}}, 4)
    for epoch in range(1, 5):
        fixed.observe(epoch, model_state(epoch), is_best=False)
    state, report = fixed.finalize(None, None, None)
    assert float(state["w"]) == pytest.approx(3.0) and report == {"enabled": True, "epochs_averaged": 3}
    saved = fixed.checkpoint()
    assert saved["swa_window"] is None and saved["swa_count"] == 3
    unfilled = tu.SwaController({"swa": {"enabled": True}}, 10)
    assert unfilled.finalize("best", None, None)[0] == "best", "fixed SWA that never started keeps the best epoch"

    around = tu.SwaController({"swa": {"enabled": True, "mode": "around_best", "half_width": 1}}, 10)
    for epoch, best in [(1, True), (2, True), (3, False)]:
        around.observe(epoch, model_state(epoch), is_best=best)
    kept, report = around.finalize(model_state(2), lambda state: 0.5, 0.4)
    assert float(kept["w"]) == pytest.approx(2.0) and report["kept"] and report["epochs_averaged"] == 3 and report["candidate_epochs"] == [1, 2, 3]
    rejected, report = around.finalize(model_state(2), lambda state: 0.3, 0.4)
    assert float(rejected["w"]) == 2.0 and not report["kept"] and report["epochs_averaged"] == 0
    resumed = tu.SwaController({"swa": {"enabled": True, "mode": "around_best", "half_width": 1}}, 10)
    resumed.restore(around.checkpoint())
    assert resumed.window.best_epoch == 2
    lonely = tu.SwaController({"swa": {"enabled": True, "mode": "around_best", "half_width": 0}}, 10)
    lonely.observe(1, model_state(1), is_best=True)
    assert lonely.finalize("best", None, None)[1]["candidate_epochs"] == [1]
    nothing = tu.SwaController({"swa": {"enabled": True, "mode": "around_best"}}, 10)
    assert nothing.finalize(None, None, None) == (None, {"enabled": True, "epochs_averaged": 0, "mode": "around_best", "candidate_epochs": [], "kept": False})
    fixed_restore = tu.SwaController({"swa": {"enabled": True}}, 10)
    fixed_restore.restore({"swa_state": None, "swa_count": 0})
    assert fixed_restore.count == 0


def test_auxiliary_loss_reads_a_models_own_method():
    assert tu.auxiliary_loss(torch.nn.Linear(1, 1)) is None

    class WithAux(torch.nn.Module):
        def auxiliary_loss(self):
            return torch.tensor(2.0)

    assert float(tu.auxiliary_loss(WithAux())) == 2.0
