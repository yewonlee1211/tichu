from __future__ import annotations

import copy
import random

from agents.policy_network import TichuPolicyValueNet

RECENT_TIER_SIZE = 3
"""How many of the newest snapshots form the "recent" tier."""

TIER_WEIGHTS = (0.10, 0.15, 0.25)
"""(early, middle, recent) shares of *all* games in tiered mode at the default 50%
live-self share -- together the 50% past-pool half (see
`training.train._sample_tiered_pool_opponent`; a different `--opponent-pool-self-share`
rescales the past-pool half but keeps these proportions). Only their ratio matters here:
`OpponentPool.sample_tiered` renormalizes over whichever tiers are non-empty."""


def tier_ranges(size: int) -> tuple[range, range, range]:
    """Splits pool indices `0..size-1` (oldest first) into (early, middle, recent)
    tiers: the newest `RECENT_TIER_SIZE` snapshots are "recent", and the rest is
    halved with the older half "early" and the newer half "middle" -- an odd
    remainder's extra snapshot goes to middle. Tiers are empty while the pool is
    still too small to fill them."""
    recent_start = max(0, size - RECENT_TIER_SIZE)
    early_end = recent_start // 2
    return range(0, early_end), range(early_end, recent_start), range(recent_start, size)


class OpponentPool:
    """An ever-growing, append-only collection of frozen past-checkpoint network
    snapshots, used as self-play training opponents so team1 isn't always a
    pure mirror of the live network -- self-relative evaluation showed that
    pure mirror self-play checkpoints don't reliably outrank earlier
    checkpoints of the same run, even when they do improve against fixed
    baselines (see 2026-07-23-m2-model-improve's non-transitivity finding).

    Nothing is ever evicted: tiered sampling (`sample_tiered`) keeps a fixed
    share of games against the run's *earliest* snapshots, which a FIFO cap
    would silently drop. The network is small enough that keeping every
    snapshot of a few-hundred-iteration run costs negligible memory."""

    def __init__(self) -> None:
        self._snapshots: list[TichuPolicyValueNet] = []

    def __len__(self) -> int:
        return len(self._snapshots)

    def add(self, network: TichuPolicyValueNet) -> None:
        """Stores a deep-copied, eval-mode snapshot of `network`'s *current*
        weights -- independent of whatever training happens to `network`
        afterward."""
        snapshot = copy.deepcopy(network)
        snapshot.eval()
        self._snapshots.append(snapshot)

    def snapshot_at(self, index: int) -> TichuPolicyValueNet:
        """The `index`-th snapshot in insertion order (0 = oldest)."""
        return self._snapshots[index]

    def sample(self, rng: random.Random) -> TichuPolicyValueNet:
        """Uniform draw over every snapshot (the legacy pool-mix mode)."""
        if not self._snapshots:
            raise ValueError("cannot sample from an empty OpponentPool")
        return rng.choice(self._snapshots)

    def sample_tiered(self, rng: random.Random) -> TichuPolicyValueNet:
        """Draws a tier by `TIER_WEIGHTS` (renormalized over the non-empty tiers,
        so an empty tier's share is redistributed proportionally rather than
        lost), then a snapshot uniformly within that tier."""
        if not self._snapshots:
            raise ValueError("cannot sample from an empty OpponentPool")
        populated = [(tier, weight) for tier, weight in zip(tier_ranges(len(self)), TIER_WEIGHTS) if len(tier) > 0]
        tiers = [tier for tier, _ in populated]
        weights = [weight for _, weight in populated]
        tier = rng.choices(tiers, weights=weights)[0]
        return self._snapshots[rng.choice(tier)]
