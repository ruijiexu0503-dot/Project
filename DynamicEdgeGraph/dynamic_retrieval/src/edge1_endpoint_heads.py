"""Symmetric residual heads for pairs of query-conditioned node representations."""

import torch
from torch import nn
from torch.nn import functional as F


class EndpointPairHead(nn.Module):
    """Return a residual to add to the sum of the two frozen endpoint logits."""

    width = 16
    modes = ("additive", "bilinear", "maxpool")

    def __init__(self, hidden_size: int, mode: str):
        super().__init__()
        if hidden_size <= 0:
            raise ValueError("hidden_size must be positive")
        if mode not in self.modes:
            raise ValueError(f"Unknown endpoint head mode {mode!r}; expected one of {self.modes}")
        self.mode = mode
        self.projection = nn.Linear(hidden_size, self.width, bias=False, dtype=torch.float32)
        self.readout = nn.Parameter(torch.zeros(self.width, dtype=torch.float32))

    def project(self, hidden: torch.Tensor) -> torch.Tensor:
        """Project each node once, sharing weights between the two edge endpoints."""
        with torch.autocast(device_type=hidden.device.type, enabled=False):
            normalized = F.layer_norm(hidden.float(), (self.projection.in_features,))
            return torch.tanh(F.linear(normalized, self.projection.weight.float()))

    def combine(self, left_z: torch.Tensor, right_z: torch.Tensor) -> torch.Tensor:
        """Score pairs of projected endpoints, preserving the leading batch dimensions."""
        with torch.autocast(device_type=left_z.device.type, enabled=False):
            left_z, right_z = left_z.float(), right_z.float()
            if self.mode == "additive":
                features = (left_z + right_z) * 0.5
            elif self.mode == "bilinear":
                features = left_z * right_z
            else:
                features = torch.maximum(left_z, right_z)
            return (features * self.readout.float()).sum(dim=-1)

    def forward(self, left: torch.Tensor, right: torch.Tensor) -> torch.Tensor:
        return self.combine(self.project(left), self.project(right))
