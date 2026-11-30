import random

import pytest
import torch

from agents.policy_network import TichuPolicyValueNet
from training.opponent_pool import OpponentPool, tier_ranges


def _small_network() -> TichuPolicyValueNet:
    return TichuPolicyValueNet(hidden_dim=16, embedding_dim=8)


def test_pool_starts_empty():
    pool = OpponentPool()

    assert len(pool) == 0


def test_sampling_an_empty_pool_raises():
    pool = OpponentPool()

    try:
        pool.sample(random.Random(0))
        assert False, "sampling an empty pool should raise"
    except ValueError:
        pass


def test_add_then_sample_returns_a_network_with_the_same_weights():
    pool = OpponentPool()
    network = _small_network()

    pool.add(network)
    sampled = pool.sample(random.Random(0))

    for original, snapshot in zip(network.parameters(), sampled.parameters()):
        assert torch.equal(original, snapshot)


def test_the_stored_snapshot_is_independent_of_further_training_on_the_source_network():
    pool = OpponentPool()
    network = _small_network()
    pool.add(network)
    before = [p.detach().clone() for p in network.parameters()]

    with torch.no_grad():
        for p in network.parameters():
            p.add_(1.0)  # simulate a gradient step mutating the live network in place

    sampled = pool.sample(random.Random(0))
    for snapshot_param, original in zip(sampled.parameters(), before):
        assert torch.equal(snapshot_param, original)


def _tagged_network(tag: int) -> TichuPolicyValueNet:
    """A small network whose every parameter equals `tag`, so a sampled snapshot's
    position in the pool can be read back off its weights."""
    network = _small_network()
    with torch.no_grad():
        for p in network.parameters():
            p.fill_(float(tag))
    return network


def _tag_of(network: TichuPolicyValueNet) -> int:
    return int(round(float(next(network.parameters()).detach().flatten()[0])))


def _pool_of(size: int) -> OpponentPool:
    pool = OpponentPool()
    for tag in range(size):
        pool.add(_tagged_network(tag))
    return pool


def test_pool_keeps_every_snapshot_it_is_given_without_eviction():
    pool = _pool_of(40)

    assert len(pool) == 40
    observed = {_tag_of(pool.sample(random.Random(seed))) for seed in range(2000)}
    assert 0 in observed, "the oldest snapshot must still be in the pool"


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        (0, (range(0, 0), range(0, 0), range(0, 0))),
        (1, (range(0, 0), range(0, 0), range(0, 1))),
        (3, (range(0, 0), range(0, 0), range(0, 3))),
        # 1 left over beyond the recent 3: an odd remainder's extra goes to middle
        (4, (range(0, 0), range(0, 1), range(1, 4))),
        (5, (range(0, 1), range(1, 2), range(2, 5))),
        # a 300-iteration run with checkpoint_every=10: 27 older snapshots split 13 / 14
        (30, (range(0, 13), range(13, 27), range(27, 30))),
    ],
)
def test_tier_ranges_split_the_non_recent_remainder_in_half(size, expected):
    assert tier_ranges(size) == expected


def _tier_frequencies(pool: OpponentPool, draws: int, seed: int) -> tuple[float, float, float]:
    early, middle, recent = tier_ranges(len(pool))
    rng = random.Random(seed)
    counts = [0, 0, 0]
    for _ in range(draws):
        tag = _tag_of(pool.sample_tiered(rng))
        tier_index = next(i for i, tier in enumerate((early, middle, recent)) if tag in tier)
        counts[tier_index] += 1
    return counts[0] / draws, counts[1] / draws, counts[2] / draws


def test_sample_tiered_draws_tiers_in_10_15_25_proportion_when_all_tiers_are_populated():
    pool = _pool_of(30)

    early, middle, recent = _tier_frequencies(pool, draws=20000, seed=0)

    # 10 : 15 : 25 out of the past-pool 50%, renormalized to 0.2 / 0.3 / 0.5
    assert early == pytest.approx(0.2, abs=0.02)
    assert middle == pytest.approx(0.3, abs=0.02)
    assert recent == pytest.approx(0.5, abs=0.02)


def test_sample_tiered_redistributes_an_empty_tiers_weight_proportionally():
    pool = _pool_of(4)  # early empty, middle = 1 snapshot, recent = 3

    early, middle, recent = _tier_frequencies(pool, draws=20000, seed=1)

    assert early == 0.0
    assert middle == pytest.approx(15 / 40, abs=0.02)
    assert recent == pytest.approx(25 / 40, abs=0.02)


def test_sample_tiered_is_uniform_within_a_tier():
    pool = _pool_of(30)
    rng = random.Random(2)

    recent_tags = [_tag_of(pool.sample_tiered(rng)) for _ in range(20000)]
    recent_counts = [recent_tags.count(tag) for tag in (27, 28, 29)]

    for count in recent_counts:
        assert count / sum(recent_counts) == pytest.approx(1 / 3, abs=0.03)


def test_sample_tiered_on_an_empty_pool_raises():
    with pytest.raises(ValueError):
        OpponentPool().sample_tiered(random.Random(0))
