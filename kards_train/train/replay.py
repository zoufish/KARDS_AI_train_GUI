"""Bounded recent-scenario buffer plus terminal reward shaping (disabled by default)."""

from __future__ import annotations

import random
from dataclasses import dataclass

import numpy as np


@dataclass
class ReplayRecord:
    seed: int
    left_deck: str
    right_deck: str
    side: str
    opponent: str
    outcome: float
    steps: int
    priority: float = 0.0


class ScenarioReplayBuffer:
    """Sampling with replacement weights recent hard cases; PPO training is still on-policy.

    Only the scenario/seed is stored—not trajectories or actions of stale policies. A round
    can mix fresh and replayed seeds; all actions are newly collected by the current policy.
    """

    def __init__(self, capacity: int = 2048, *, recent_bias: float = 2.0, hard_bias: float = 0.3):
        if capacity < 1 or recent_bias < 0 or hard_bias < 0:
            raise ValueError("capacity must be positive, weights nonnegative")
        self.capacity = capacity
        self.recent_bias, self.hard_bias = recent_bias, hard_bias
        self.records: list[ReplayRecord] = []

    def add(self, record: ReplayRecord):
        if len(self.records) >= self.capacity:
            self.records.pop(0)
        self.records.append(record)

    def sample(self, rng, replay_rate: float = 0.25) -> ReplayRecord | None:
        if rng.random() >= replay_rate or not self.records:
            return None
        n = len(self.records)
        pos = np.arange(n, dtype=np.float64)
        weights = 1.0 + self.recent_bias * pos / max(1, n - 1) + self.hard_bias * np.array(
            [float(r.outcome <= 0) for r in self.records])
        return self.records[int(rng.choice(n, p=weights / weights.sum()))]

    def __len__(self):
        return len(self.records)


def terminal_reward(total, outcome: float = 0.0, *, early_turn_bonus: float = 0.0,
                    protected_card_bonus: float = 0.0, hand_threshold: int = 0) -> float:
    """Default terminal 1/-1/0; optional bounded setup outweighs no final win or loss.

    Intermediate calls with ``outcome=0`` return zero. Configuration validation forbids
    enabling shaping in baseline runs; callers must explicitly opt in and report metrics.
    """
    if total and abs(total) != 1:
        raise ValueError("outcome must be win +1, draw/loss 0, or loss -1")
    value = float(total)
    if outcome > 0 and value > 0:
        value += max(0.0, early_turn_bonus) + max(0.0, protected_card_bonus)
    elif outcome < 0 and value < 0 and hand_threshold > 0:
        # Hardly visible; bounded place-holder for an explicitly configured experimental shaping mode.
        value = max(value, -1.0)
    return value
