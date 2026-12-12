import sys
from pathlib import Path

import pytest
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from edge1_endpoint_heads import EndpointPairHead


MODES = ("additive", "bilinear", "maxpool")


def test_matched_parameter_counts_and_initialization():
    initial_states = []
    for mode in MODES:
        torch.manual_seed(17)
        head = EndpointPairHead(12, mode)
        assert sum(p.numel() for p in head.parameters()) == 12 * 16 + 16
        assert set(head.state_dict()) == {"projection.weight", "readout"}
        assert torch.count_nonzero(head.readout) == 0
        initial_states.append(head.state_dict())
    for state in initial_states[1:]:
        for key, value in state.items():
            torch.testing.assert_close(value, initial_states[0][key], rtol=0, atol=0)


@pytest.mark.parametrize("mode", MODES)
def test_zero_residual_and_gradient_flow(mode):
    torch.manual_seed(37)
    head = EndpointPairHead(12, mode)
    left, right = torch.randn(4, 12), torch.randn(4, 12)
    baseline = torch.randn(4) + torch.randn(4)
    correction = head(left, right)
    assert correction.shape == (4,)
    torch.testing.assert_close(baseline + correction, baseline, atol=0, rtol=0)
    optimizer = torch.optim.SGD(head.parameters(), lr=0.1)
    correction.sum().backward()
    assert torch.count_nonzero(head.readout.grad) > 0
    assert torch.count_nonzero(head.projection.weight.grad) == 0
    optimizer.step()
    optimizer.zero_grad()
    head(left, right).sum().backward()
    assert torch.isfinite(head.projection.weight.grad).all()
    assert torch.count_nonzero(head.projection.weight.grad) > 0


@pytest.mark.parametrize("mode", MODES)
def test_cache_order_determinism_and_checkpoint_reconstruction(mode):
    torch.manual_seed(13)
    head = EndpointPairHead(12, mode)
    with torch.no_grad():
        head.readout.copy_(torch.linspace(-1, 1, 16))
    nodes = torch.randn(24, 12)
    left, right = torch.triu_indices(24, 24, offset=1)
    projected = head.project(nodes)
    assert projected.shape == (24, 16)
    assert projected.abs().max().item() <= 1
    expected = head.combine(projected[left], projected[right])
    assert expected.shape == (276,)
    torch.testing.assert_close(head(nodes[left], nodes[right]), expected)
    torch.testing.assert_close(head(nodes[right], nodes[left]), expected)
    restored = EndpointPairHead(12, mode)
    restored.load_state_dict(head.state_dict())
    assert torch.equal(restored.eval()(nodes[0], nodes[1]), restored.train()(nodes[1], nodes[0]))
    torch.testing.assert_close(restored(nodes[left], nodes[right]), expected)


@pytest.mark.parametrize("mode", MODES)
def test_cache_dtype_under_cpu_autocast(mode):
    torch.manual_seed(42)
    head = EndpointPairHead(12, mode)
    with torch.no_grad():
        head.readout.fill_(1)
    nodes = torch.randn(3, 12).to(torch.bfloat16)
    expected = head(nodes.float(), nodes.float().roll(1, dims=0))
    with torch.autocast(device_type="cpu", dtype=torch.bfloat16):
        z = head.project(nodes)
        actual = head.combine(z, z.roll(1, dims=0))
    assert z.dtype == actual.dtype == torch.float32
    torch.testing.assert_close(actual, expected, rtol=0, atol=0)


@pytest.mark.parametrize("mode", MODES)
def test_four_distinct_endpoints_repairing_contrast(mode):
    head = EndpointPairHead(4, mode)
    with torch.no_grad():
        head.projection.weight.zero_()
        head.projection.weight[0, 0] = 1
        head.readout[0] = 1
    nodes = torch.tensor([[2., -2., 0., 0.], [1., -2., 1., 0.],
                          [-2., 2., 0., 0.], [-1., 2., -1., 0.]])
    a, b, c, d = nodes
    contrast = head(a, b) + head(c, d) - head(a, c) - head(b, d)
    if mode == "additive":
        torch.testing.assert_close(contrast, torch.tensor(0.), rtol=0, atol=1e-6)
    elif mode == "bilinear":
        assert contrast.item() > 0.5
    else:
        assert contrast.item() < -0.5


def test_invalid_mode_and_dimension():
    with pytest.raises(ValueError, match="mode"):
        EndpointPairHead(4, "meanpool")
    with pytest.raises(ValueError, match="hidden_size"):
        EndpointPairHead(0, "maxpool")
