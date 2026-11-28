"""lab/moe_heads.py (V6.7.2): the mixture-of-experts rank heads, their gates, load balance, install, export and the interpreter's run of them."""

from __future__ import annotations

import pytest

torch = pytest.importorskip("torch")
from torch import nn  # noqa: E402

from lab import moe_heads as mh  # noqa: E402

NAMES = ["f0", "f1", "f2", "asset_class_equity", "asset_class_bond", "asset_class_forex", "asset_class_crypto"]


def test_class_positions_follow_the_class_order_and_refuse_a_missing_class():
    assert mh.class_input_indices(NAMES) == [3, 4, 5, 6]
    assert mh.class_input_indices(NAMES, ["crypto", "equity"]) == [6, 3]
    with pytest.raises(ValueError, match="no asset_class_ column for future"):
        mh.class_input_indices(NAMES, ["future"])


def test_a_learned_gate_mixes_its_experts_and_keeps_its_weights():
    torch.manual_seed(0)
    head = mh.MoEHead(4, 3, gate="learned")
    hidden, raw = torch.randn(5, 4), torch.zeros(5, 7)
    out = head(hidden, raw)
    assert out.shape == (5, 1) and head.last_gate.shape == (5, 3)
    assert torch.allclose(head.last_gate.sum(dim=1), torch.ones(5))
    assert torch.allclose(out, (head.last_gate * head.experts(hidden)).sum(dim=1, keepdim=True))


def test_an_asset_class_gate_routes_each_row_to_its_class_and_a_classless_row_to_all():
    head = mh.MoEHead(4, 99, gate="asset_class", class_indices=[3, 4, 5, 6])
    assert head.n_experts == 4, "the class count sets the expert count"
    raw = torch.zeros(3, 7)
    raw[0, 4] = 1.0  # bond
    raw[1, 6] = 1.0  # crypto
    gate = head.gate_weights(torch.randn(3, 4), raw)
    assert torch.equal(gate[0], torch.tensor([0.0, 1.0, 0.0, 0.0])) and torch.equal(gate[1], torch.tensor([0.0, 0.0, 0.0, 1.0]))
    assert torch.allclose(gate[2], torch.full((4,), 0.25)), "a row of no listed class gets the uniform mix"
    assert "class_index" not in head.state_dict(), "the class positions travel in the export, not the weights"


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"gate": "softmax"}, "unknown MoE gate"),
    ({"gate": "asset_class", "class_indices": []}, "needs the asset_class_ input positions"),
    ({"gate": "learned", "n_experts": 1}, "at least 2 experts"),
])
def test_a_bad_head_is_refused(kwargs, message):
    arguments = {"in_dim": 4, "n_experts": kwargs.pop("n_experts", 3), **kwargs}
    with pytest.raises(ValueError, match=message):
        mh.MoEHead(**arguments)


def test_the_load_balance_is_one_when_even_and_k_when_one_expert_takes_every_row():
    assert float(mh.load_balance_loss(torch.full((6, 3), 1 / 3))) == pytest.approx(1.0)
    collapsed = torch.zeros(6, 3)
    collapsed[:, 1] = 1.0
    assert float(mh.load_balance_loss(collapsed)) == pytest.approx(3.0)
    with pytest.raises(ValueError, match="non-empty"):
        mh.load_balance_loss(torch.zeros(0, 3))
    with pytest.raises(ValueError, match="non-empty"):
        mh.load_balance_loss(torch.zeros(3))


class _Net(nn.Module):
    def __init__(self):
        super().__init__()
        self.head_rank_20d = nn.Linear(4, 1)
        self.head_rank_5d = nn.Linear(4, 1)


def test_install_replaces_only_the_listed_heads_and_records_the_balance_weight():
    net = _Net()
    assert mh.install_moe_heads(net, 4, None, NAMES) == [] and net.moe_head_names == () and mh.moe_auxiliary_loss(net) is None
    assert mh.install_moe_heads(net, 4, {"enabled": False}, NAMES) == []
    assert mh.install_moe_heads(net, 4, {"enabled": True, "heads": ["rank_20d"], "experts": 2, "balance_weight": 0.5}, NAMES) == ["rank_20d"]
    assert isinstance(net.head_rank_20d, mh.MoEHead) and isinstance(net.head_rank_5d, nn.Linear) and net.moe_balance_weight == 0.5
    hidden, raw = torch.randn(3, 4), torch.zeros(3, 7)
    assert mh.moe_auxiliary_loss(net) is None, "no forward yet: no gate to balance"
    assert mh.run_head(net, "rank_20d", hidden, raw).shape == (3,) and mh.run_head(net, "rank_5d", hidden, raw).shape == (3,)
    assert float(mh.moe_auxiliary_loss(net)) == pytest.approx(0.5 * float(mh.load_balance_loss(net.head_rank_20d.last_gate)))
    assert mh.gate_weights_for_rows(net, "rank_20d").shape == (3, 2) and mh.gate_weights_for_rows(net, "rank_5d") is None
    with pytest.raises(ValueError, match="no linear head 'rank_20d'"):
        mh.install_moe_heads(net, 4, {"enabled": True, "heads": ["rank_20d"]}, NAMES)


def test_an_asset_class_install_has_no_balance_loss():
    net = _Net()
    mh.install_moe_heads(net, 4, {"enabled": True, "gate": "asset_class", "heads": ["rank_20d"]}, NAMES)
    raw = torch.zeros(2, 7)
    raw[:, 3] = 1.0
    mh.run_head(net, "rank_20d", torch.randn(2, 4), raw)
    assert net.moe_balance_weight == 0.0 and mh.moe_auxiliary_loss(net) is None


def test_each_gate_exports_its_own_entry():
    learned = mh.export_moe_head(mh.MoEHead(4, 3), "head_rank_20d")
    assert learned["gate"] == {"kind": "learned", "weight_key": "head_rank_20d.gate_layer.weight", "bias_key": "head_rank_20d.gate_layer.bias"}
    assert learned["experts"] == {"weight_key": "head_rank_20d.experts.weight", "bias_key": "head_rank_20d.experts.bias", "count": 3}
    by_class = mh.export_moe_head(mh.MoEHead(4, 0, gate="asset_class", class_indices=[6, 3]), "head_rank_5d")
    assert by_class["type"] == "moe" and by_class["gate"] == {"kind": "input_onehot", "indices": [6, 3]}
