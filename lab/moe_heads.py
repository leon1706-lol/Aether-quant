"""Mixture-of-experts rank heads (V6.7.2): a head made of K linear experts over the trunk's output, mixed per row by a gate.

The legacy regime experts in `moe/` mix whole networks by a hand-written table and only ever reach the 1-day direction blend. These
heads instead sit inside the networks that produce the book's scores (`rank_20d`, `rank_5d`, `sector_neutral_rank_20d`) and train end
to end with them:

- gate "learned": softmax(Linear(trunk -> K)), with the Switch-style load-balance term `load_balance_loss` so the gate cannot settle
  on one expert;
- gate "asset_class": the row's asset-class one-hot (the model's own `asset_class_*` inputs), so each class has its own expert on a
  shared trunk. A row of none of the listed classes gets the uniform mix.

`export_moe_head` writes the head as `{"type": "moe", ...}`; `inference/exported_model.py` runs it torch-free.
"""

from __future__ import annotations

from typing import Any

import torch
from torch import nn

GATES = ("learned", "asset_class")
DEFAULT_CLASSES = ("equity", "bond", "forex", "crypto")
DEFAULT_MOE_HEADS = ("rank_20d", "rank_5d", "sector_neutral_rank_20d")


def class_input_indices(feature_names: list[str], classes: tuple[str, ...] | list[str] = DEFAULT_CLASSES) -> list[int]:
    """The positions of `asset_class_<class>` in the model's input names, in `classes` order. Refuses a missing class."""
    missing = [name for name in classes if f"asset_class_{name}" not in feature_names]
    if missing:
        raise ValueError(f"the model inputs have no asset_class_ column for {', '.join(missing)}")
    return [feature_names.index(f"asset_class_{name}") for name in classes]


class MoEHead(nn.Module):
    """One rank head as a mixture of linear experts. `forward(hidden, raw)` takes the trunk's output and the row's raw model input
    (the gate of an asset-class head reads it) and returns (rows, 1), the shape of the single Linear head it replaces. The last gate
    weights are kept in `last_gate` for the load-balance loss and the diagnostics."""

    def __init__(self, in_dim: int, n_experts: int, gate: str = "learned", class_indices: list[int] | None = None) -> None:
        super().__init__()
        if gate not in GATES:
            raise ValueError(f"unknown MoE gate {gate!r}: one of {', '.join(GATES)}")
        if gate == "asset_class":
            if not class_indices:
                raise ValueError("an asset_class gate needs the asset_class_ input positions")
            n_experts = len(class_indices)
            self.register_buffer("class_index", torch.tensor(list(class_indices), dtype=torch.long), persistent=False)
            self.gate_layer = None
        else:
            if int(n_experts) < 2:
                raise ValueError(f"a learned gate needs at least 2 experts, got {n_experts}")
            self.gate_layer = nn.Linear(in_dim, int(n_experts))
        self.gate_kind = gate
        self.n_experts = int(n_experts)
        self.experts = nn.Linear(in_dim, int(n_experts))
        self.last_gate: torch.Tensor | None = None

    def gate_weights(self, hidden: torch.Tensor, raw: torch.Tensor) -> torch.Tensor:
        if self.gate_layer is not None:
            return torch.softmax(self.gate_layer(hidden), dim=-1)
        onehot = raw.index_select(-1, self.class_index)
        total = onehot.sum(dim=-1, keepdim=True)
        uniform = torch.full_like(onehot, 1.0 / onehot.shape[-1])
        return torch.where(total > 0, onehot / total.clamp_min(1e-12), uniform)

    def forward(self, hidden: torch.Tensor, raw: torch.Tensor) -> torch.Tensor:
        gate = self.gate_weights(hidden, raw)
        self.last_gate = gate
        return (gate * self.experts(hidden)).sum(dim=-1, keepdim=True)


def load_balance_loss(gate: torch.Tensor) -> torch.Tensor:
    """K times the sum over experts of the squared mean gate weight (the Switch Transformer's importance term with soft routing):
    1 when every expert gets the same mean weight, K when one expert takes every row."""
    if gate.ndim != 2 or gate.shape[0] == 0:
        raise ValueError(f"load_balance_loss needs a non-empty (rows, experts) gate, got shape {tuple(gate.shape)}")
    importance = gate.mean(dim=0)
    return gate.shape[-1] * (importance**2).sum()


def install_moe_heads(model: nn.Module, in_dim: int, moe_config: dict[str, Any] | None, feature_names: list[str]) -> list[str]:
    """Replaces the model's `head_<name>` Linear for every head `moe_config["heads"]` lists with a MoEHead, after the model built its
    plain heads (so a model without MoE keeps its parameters and their initialisation order). Returns the replaced head names, and
    records them and the balance weight on the model for `forward` and `auxiliary_loss`."""
    model.moe_head_names = ()
    model.moe_balance_weight = 0.0
    if not moe_config or not moe_config.get("enabled", False):
        return []
    gate = str(moe_config.get("gate", "learned"))
    indices = class_input_indices(feature_names, tuple(moe_config.get("classes", DEFAULT_CLASSES))) if gate == "asset_class" else None
    names = [str(name) for name in moe_config.get("heads", DEFAULT_MOE_HEADS)]
    for name in names:
        if not isinstance(getattr(model, f"head_{name}", None), nn.Linear):
            raise ValueError(f"the model has no linear head {name!r} to turn into a mixture of experts")
        setattr(model, f"head_{name}", MoEHead(in_dim, int(moe_config.get("experts", 4)), gate=gate, class_indices=indices))
    model.moe_head_names = tuple(names)
    model.moe_balance_weight = float(moe_config.get("balance_weight", 0.01)) if gate == "learned" else 0.0
    return names


def run_head(model: nn.Module, name: str, hidden: torch.Tensor, raw: torch.Tensor) -> torch.Tensor:
    """A head's output (rows,) whether it is a plain Linear or a MoEHead."""
    module = getattr(model, f"head_{name}")
    return (module(hidden, raw) if isinstance(module, MoEHead) else module(hidden)).squeeze(-1)


def moe_auxiliary_loss(model: nn.Module) -> torch.Tensor | None:
    """The summed load-balance loss of the model's learned MoE heads from their last forward pass, times its balance weight; None
    when the model has none."""
    weight = float(getattr(model, "moe_balance_weight", 0.0))
    if weight <= 0:
        return None
    gates = [getattr(model, f"head_{name}").last_gate for name in getattr(model, "moe_head_names", ())]
    gates = [gate for gate in gates if gate is not None]
    if not gates:
        return None
    return weight * sum(load_balance_loss(gate) for gate in gates)


def export_moe_head(module: MoEHead, key_prefix: str) -> dict[str, Any]:
    """The export entry of one MoE head, read by inference/exported_model.py's `_moe_head`."""
    if module.gate_layer is not None:
        gate: dict[str, Any] = {"kind": "learned", "weight_key": f"{key_prefix}.gate_layer.weight", "bias_key": f"{key_prefix}.gate_layer.bias"}
    else:
        gate = {"kind": "input_onehot", "indices": [int(index) for index in module.class_index.tolist()]}
    return {
        "type": "moe",
        "gate": gate,
        "experts": {"weight_key": f"{key_prefix}.experts.weight", "bias_key": f"{key_prefix}.experts.bias", "count": module.n_experts},
    }


def gate_weights_for_rows(model: nn.Module, head: str) -> torch.Tensor | None:
    """The gate weights of `head` from the model's last forward pass (the diagnostics read them), or None for a plain head."""
    module = getattr(model, f"head_{head}", None)
    return module.last_gate if isinstance(module, MoEHead) else None
