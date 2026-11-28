"""lab/architectures.py: the production networks build with their heads, and their exports run in the numpy forward pass.
(The trainers' own files, test_train_multitask*.py and test_train_sequence*.py, test them in depth through train.py.)"""

from __future__ import annotations

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from inference.exported_model import run_exported_model, run_exported_multitask_model, run_exported_sequence_multitask_model  # noqa: E402
from lab import architectures as arch  # noqa: E402


def test_the_networks_are_the_ones_train_py_names():
    import train

    for name in ("AetherNet", "AetherNetMultiTaskHorizons", "AetherNetSequenceMultiTaskHorizons", "export_state_dict", "horizon_head_specs"):
        assert getattr(train, name) is getattr(arch, name)


def test_each_network_exports_to_the_same_numbers_the_numpy_pass_computes():
    torch.manual_seed(0)
    rows = torch.randn(3, 5)
    baseline = arch.AetherNet(input_dim=5, hidden_layers=[4], dropout=0.0).eval()
    export = {"export": {"architecture": arch.export_architecture(baseline), "state_dict": arch.export_state_dict(baseline)}}
    assert run_exported_model(export, rows[0].tolist()) == pytest.approx(float(torch.sigmoid(baseline(rows[:1]))[0]), abs=1e-5), "the export ends in the sigmoid"

    multi = arch.AetherNetMultiTaskHorizons(input_dim=5, hidden_layers=[4], dropout=0.0).eval()
    outputs = multi(rows)
    assert {"rank_20d", "direction_20d", "rank_5d"} <= set(outputs)
    export = {"export": arch.export_multitask_horizons_architecture(multi) | {"state_dict": arch.export_state_dict(multi)}}
    assert run_exported_multitask_model(export, rows[0].tolist())["rank_20d"] == pytest.approx(float(outputs["rank_20d"][0]), abs=1e-5)

    sequence = arch.AetherNetSequenceMultiTaskHorizons(input_dim=5, channels=[4], kernel_size=2, dropout=0.0).eval()
    windows = torch.randn(2, 6, 5)
    scores = sequence(windows)["rank_20d"]
    export = {"export": arch.export_sequence_multitask_horizons_architecture(sequence) | {"state_dict": arch.export_state_dict(sequence)}}
    assert run_exported_sequence_multitask_model(export, windows[0].tolist())["rank_20d"] == pytest.approx(float(scores[0]), abs=1e-5)


def test_head_specs_and_building_blocks():
    config = arch.resolve_horizon_head_config({})
    specs = arch.horizon_head_specs(config)
    assert "rank_20d" in specs and arch.enabled_extra_heads(config) == ()
    assert isinstance(arch.build_activation("relu"), torch.nn.ReLU) and arch.build_normalization("none", 4) is None
    assert np.isfinite(arch.AetherNetMultiTask(input_dim=3, hidden_layers=[2], dropout=0.0)(torch.zeros(1, 3))[0].detach().numpy()).all()


# V6.7.2: residual trunks and mixture-of-experts rank heads, exported and run torch-free

_RAW_HEADS = ("magnitude", "volatility", "rank_5d", "rank_20d", "sector_neutral_rank_20d", "residual_rank_5d", "residual_rank_20d", "beta_neutral_rank_20d")
_NAMES = ["f0", "f1", "f2", "f3", "f4", "f5", "asset_class_equity", "asset_class_bond", "asset_class_forex", "asset_class_crypto"]


def _class_rows(rows: int) -> torch.Tensor:
    features = torch.randn(rows, 10)
    features[:, 6:] = 0.0
    features[torch.arange(rows), 6 + torch.arange(rows) % 4] = 1.0
    features[-1, 6:] = 0.0  # a row of no listed class: the uniform mix
    return features


@pytest.mark.parametrize("moe", [None, {"enabled": True, "gate": "learned", "experts": 3}, {"enabled": True, "gate": "asset_class"}])
def test_residual_and_moe_networks_export_to_the_numbers_the_numpy_pass_computes(moe):
    from inference.exported_model import run_exported_multitask_model_rows, run_exported_sequence_multitask_model_batched

    torch.manual_seed(1)
    multi = arch.AetherNetMultiTaskHorizons(10, [8, 8, 8], 0.0, "relu", "layernorm", residual=True, moe=moe, feature_names=_NAMES).eval()
    assert multi.residual_spans == ((3, 5), (6, 8))
    rows = _class_rows(5)
    with torch.no_grad():
        expected = multi(rows)
    export = arch.export_multitask_horizons_architecture(multi)
    assert [layer["type"] for layer in export["trunk"]].count("residual_save") == 2
    payload = {"export": {**export, "state_dict": arch.export_state_dict(multi)}}
    batched = run_exported_multitask_model_rows(payload, rows.tolist())
    single = run_exported_multitask_model(payload, rows[0].tolist())
    for head in _RAW_HEADS:
        assert [row[head] for row in batched] == pytest.approx(expected[head].tolist(), abs=1e-5)
        assert single[head] == pytest.approx(float(expected[head][0]), abs=1e-5)

    sequence = arch.AetherNetSequenceMultiTaskHorizons(10, [8, 8, 8], 3, 0.0, "layernorm", residual=True, moe=moe, feature_names=_NAMES).eval()
    assert sequence.residual_layers == (1, 2)
    windows = torch.randn(4, 6, 10)
    windows[:, :, 6:] = 0.0
    windows[:, -1, 7] = 1.0
    with torch.no_grad():
        expected = sequence(windows)
    payload = {"export": {**arch.export_sequence_multitask_horizons_architecture(sequence), "state_dict": arch.export_state_dict(sequence)}}
    batched = run_exported_sequence_multitask_model_batched(payload, windows.tolist())
    single = run_exported_sequence_multitask_model(payload, windows[2].tolist())
    for head in _RAW_HEADS:
        assert [row[head] for row in batched] == pytest.approx(expected[head].tolist(), abs=1e-5)
        assert single[head] == pytest.approx(float(expected[head][2]), abs=1e-5)


def test_a_moe_network_has_a_balance_loss_and_a_plain_one_has_none():
    torch.manual_seed(2)
    plain = arch.AetherNetMultiTaskHorizons(10, [4], 0.0)
    plain(torch.randn(3, 10))
    assert plain.auxiliary_loss() is None and plain.residual_spans == ()
    learned = arch.AetherNetSequenceMultiTaskHorizons(10, [4], 2, 0.0, moe={"enabled": True, "experts": 2}, feature_names=_NAMES)
    learned(torch.randn(3, 5, 10))
    assert float(learned.auxiliary_loss()) > 0 and learned.residual_layers == ()


def test_a_plain_network_keeps_its_parameters_and_its_initialisation():
    torch.manual_seed(3)
    before = arch.AetherNetMultiTaskHorizons(6, [4, 4], 0.1).state_dict()
    torch.manual_seed(3)
    after = arch.AetherNetMultiTaskHorizons(6, [4, 4], 0.1, residual=False, moe=None).state_dict()
    assert before.keys() == after.keys() and all(torch.equal(before[key], after[key]) for key in before)


def test_a_moe_head_with_a_final_activation_is_refused():
    net = arch.AetherNetMultiTaskHorizons(10, [4], 0.0, moe={"enabled": True, "heads": ["direction_5d"]}, feature_names=_NAMES)
    with pytest.raises(ValueError, match="without a final activation"):
        arch.export_multitask_horizons_architecture(net)
