"""Frozen policy-pool sampling. The learner holds the only mutable network."""

from __future__ import annotations

import copy
import hashlib
import threading
from pathlib import Path

import numpy as np
import torch

from kards_train.agents.mlp_policy import MLPPolicy
from kards_train.env.kards_env import ACTION_SIZE
from kards_train.env.opponents import FrozenModelOpponent, OpponentPolicy, RandomLegalOpponent, RuleOpponent


class OpponentPool:
    def __init__(self, paths=(), seed: int = 0):
        self.rng = np.random.Generator(np.random.PCG64(seed))
        self.lock = threading.RLock()
        self.entries: list[dict] = []
        for path in paths:
            self.add(path)

    def _add_policy(self, policy: MLPPolicy, uid: str):
        # Private clone + eval + no gradients: learner optimizers cannot modify this member.
        frozen = copy.deepcopy(policy).cpu().eval().requires_grad_(False)
        with self.lock:
            entry = {"id": uid, "policy": frozen}
            self.entries.append(entry)
        return entry

    def add(self, path):
        opponent = FrozenModelOpponent(path)
        with self.lock:
            self.entries.append({"id": str(Path(path).resolve()), "policy": opponent.policy})

    def freeze(self, policy: MLPPolicy, step: int, max_size: int = 0, persist_dir=None):
        snapshot = {k: v.detach().cpu().clone() for k, v in policy.state_dict().items()}
        digest = hashlib.sha256()
        for name in sorted(snapshot):
            digest.update(name.encode())
            digest.update(snapshot[name].contiguous().numpy().tobytes())
        uid = f"epoch-{step:08d}-{digest.hexdigest()[:10]}"
        with self.lock:
            if any(e["id"].startswith(f"epoch-{step:08d}-") for e in self.entries):
                raise ValueError("opponent was already frozen for this learner step")
            if persist_dir is not None:
                # Accumulate full payload history without deserializing pickle for opponent loading.
                path = Path(persist_dir) / "opponents" / (uid + ".pt")
                path.parent.mkdir(parents=True, exist_ok=True)
                torch.save({"format": "kards-mlp-ppo-v1", "architecture": "mlp", "obs_size": 204,
                            "action_size": ACTION_SIZE, "hidden": policy.encoder[0].out_features,
                            "model": snapshot, "optimizer_step": step,
                            "config": {"train_side": policy.train_side if hasattr(policy, "train_side") else "Left", "frozen_pool": True}}, path)
                snapshot_file = str(path.resolve())
            entry = self._add_policy(policy, uid)
            if persist_dir is not None:
                entry["checkpoint"] = snapshot_file
            # Queue-style oldest-first eviction preserves a recent window of frozen snapshots.
            if max_size > 0 and len(self.entries) > max_size:
                self.entries.pop(0)
        return entry["id"]

    def select(self, rng, *, latest_rate: float = 0.5):
        if not self.entries:
            raise RuntimeError("cannot sample an empty opponent pool")
        if rng.random() < latest_rate:
            return self.entries[-1]
        return self.entries[int(rng.integers(len(self.entries)))]


class PoolOpponent(OpponentPolicy):
    def __init__(self, pool: OpponentPool, *, seed: int = 0, temperature: float = 1.0,
                 hybrid_rate: float = 0.0, latest_rate: float = 0.5, anchors=("random", "rule")):
        self.pool, self.seed, self.temperature = pool, seed, temperature
        self.hybrid_rate, self.latest_rate = hybrid_rate, latest_rate
        self.anchors = anchors
        self.rng = np.random.Generator(np.random.PCG64(seed))
        self.lock = threading.Lock()
        self.current = None
        self.member_id = None
        self.game_id = 0

    def _choose(self):
        with self.pool.lock:
            if len(self.pool.entries) > 0 and self.rng.random() >= self.hybrid_rate:
                member = self.pool.select(self.rng, latest_rate=self.latest_rate)
                self.member_id = member["id"]
                self.current = FrozenModelOpponent.__new__(FrozenModelOpponent)
                self.current.policy = member["policy"]
                self.current.temperature = self.temperature
                self.current.rng = np.random.default_rng(self.game_id)
                return
            kind = self.anchors[int(self.rng.integers(len(self.anchors)))]
            self.member_id = kind
            self.current = RandomLegalOpponent(self.game_id) if kind == "random" else RuleOpponent(self.game_id)

    def act(self, obs, mask, raw_state, *, training: bool = True) -> int:
        with self.lock:
            if self.current is None:
                self._choose()
            if isinstance(self.current, FrozenModelOpponent):
                return self.current.act(obs, mask, raw_state, training=True)
            return self.current.act(obs, mask, raw_state)

    def on_episode_end(self):
        with self.lock:
            self.game_id += 1
            self.current = None
