"""Opponent policies consume the same observations and legal action masks as the agent."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

import numpy as np
import torch

ACTION_SIZE = 299
ACTION_GROUPS = {"play": (0, 159), "end_turn": (290, 290), "choice": (291, 298),
                 "attack": (160, 169), "move_to_front": (171, 171), "move_to_back": (172, 172),
                 "unit": (160, 289)}
_field = None  # Lazily bound below; Opponents are imported to construct environments.


def action_group(message, mask):
    raw = message.get("raw_state", {})
    acts = _field(raw, "legal_actions", "legalActions", default=[])
    if acts and isinstance(acts[0], dict):
        kinds = {_field(a, "type") for a in acts}
        if "ChooseCard" in kinds and mask[291:].any():
            return "choice"
        for kind, name in (("Attack", "attack"), ("MoveToFrontline", "move_to_front"),
                           ("MoveToSupport", "move_to_back"), ("PlayCard", "play")):
            if kind in kinds:
                return {"Attack": "attack", "MoveToFrontline": "move_to_front",
                        "MoveToSupport": "move_to_back", "PlayCard": "play"}[kind]
    for group in ("choice", "unit", "play", "end_turn"):
        lo, hi = ACTION_GROUPS[group]
        if mask[lo:hi + 1].any():
            return group
    return "none"


class OpponentPolicy(ABC):
    @abstractmethod
    def act(self, obs: np.ndarray, mask: np.ndarray, raw_state: dict) -> int:
        ...


def legal_uniform(rng: np.random.Generator, mask: np.ndarray) -> int:
    legal = np.flatnonzero(mask)
    if not len(legal):
        raise ValueError("cannot choose from an empty legal action set")
    return int(legal[int(rng.integers(0, len(legal)))])


class RandomLegalOpponent(OpponentPolicy):
    def __init__(self, seed: int = 0):
        self.seed = int(seed)
        self.rng = np.random.default_rng(seed)
        self.on_episode_end()

    def on_episode_end(self):
        self._seed_sequence = self.rng.bit_generator.seed_seq
        self._game = getattr(self, "_game", -1) + 1
        # Child streams make replay/self-play choices independent of opponent-sampling RNG.
        self.rng = np.random.default_rng(self._seed_sequence.spawn(1)[0])

    def act(self, obs, mask, raw_state) -> int:
        legal = np.flatnonzero(mask)
        if not len(legal):
            raise ValueError("cannot choose from an empty legal action set")
        return int(legal[int(self.rng.integers(0, len(legal)))])


class RuleOpponent(OpponentPolicy):
    """Fixed priority: pending choice → killing attacks → damage attacks → play → move → end.

    This is intentionally a baseline, not an attempt to replicate a human KARDS strategy.
    """

    def __init__(self, seed: int = 0):
        self.rng = np.random.default_rng(seed)

    def act(self, obs, mask, raw_state) -> int:
        if action_group({"raw_state": raw_state}, mask) == "choice":
            # Prefer the first legal branch when an effect needs a follow-up selection.
            return int(np.flatnonzero(mask)[0])
        legal = np.flatnonzero(mask)
        if not len(legal):
            raise ValueError("cannot choose from an empty legal action set")
        rank_by_index = {}
        for rank, name in enumerate(("play", "attack", "move_to_front", "move_to_back")):
            lo, hi = ACTION_GROUPS[name]
            rank_by_index.update({i: rank for i in legal if lo <= i <= hi})
        if not rank_by_index:
            return int(legal[0])
        candidates = np.array(sorted(rank_by_index), dtype=np.int64)
        acts = raw_state.get("legalActions", raw_state.get("legal_actions", []))
        by_index = {}
        for item in acts:
            if isinstance(item, dict):
                idx = _field(item, "actionIndex", "index")
                if idx is not None:
                    by_index[idx] = {str(k).lower(): v for k, v in item.items()}
        def info(i):
            return by_index.get(i, acts[i] if i < len(acts) and isinstance(acts[i], dict) else {})
        side = _field(raw_state, "currentSide", "current_side") or "Left"
        if side is None:
            side = next((c.get("owner") for c in raw_state.get(
                "currentPlayer", {}).get("hand", []) if isinstance(c, dict)), None)
        player = raw_state.get("player", {})
        foe = player.get("opponent" if side == "player" else "current", {})
        enemy = {int(c["id"]): c for c in [*foe.get("board", []), *foe.get("frontline", [])]
                 if isinstance(c, dict) and "id" in c}
        def damage_of(match):
            return next((float(match[k]) for k in ("damage", "attack", "sourceattack", "sourceAttack")
                         if isinstance(match.get(k), (int, float))), 0.0)
        def defense_of(i):
            target_id = info(i).get("targetid", info(i).get("targetId", -1))
            return float(enemy.get(int(target_id), {}).get("defense", enemy.get("defense", enemy.get("health", -1))))
        def attacks():
            result = []
            for i in legal:
                idx = int(i)
                match = info(idx)
                if str(match.get("type", "")).lower() != "attack":
                    continue
                target_id = match.get("targetid", match.get("targetId"))
                target = enemy.get(int(target_id)) if isinstance(target_id, (int, str)) and str(target_id).lstrip("-").isdigit() else None
                damage = damage_of(match)
                # Prefer removing a unit (including guard) over face damage, then prioritize cost.
                cost = float(target.get("kredits", target.get("cost", 0))) if target is not None else 0.0
                result.append((damage, cost, idx))
            return result
        striking = attacks()
        kills = [a for a in striking if a[0] >= defense_of(a[2]) >= 0]
        if kills:
            return max(kills)[2]
        if striking:
            return max(striking)[2]
        # Prefer play over attack (after the strike phase), then movement; deterministic tie-break by index.
        return min((rank_by_index[int(i)], int(i)) for i in candidates)[1]


class FrozenModelOpponent(OpponentPolicy):
    """Private CPU eval copy of a history checkpoint, with masked stochastic sampling."""

    def __init__(self, path: str | Path, *, temperature: float = 1.0, device: str = "cpu", seed: int = 0):
        if temperature <= 0:
            raise ValueError("sampling temperature must be positive")
        from kards_train.agents.mlp_policy import load_policy
        self.policy = load_policy(path, device=device)
        self.policy.eval()
        # detach from any external model/optimizer state to guarantee a frozen opponent.
        self.policy.requires_grad_(False)
        self.temperature = float(temperature)
        self.seed = int(seed)
        self.rng = np.random.Generator(np.random.PCG64(seed))

    def act(self, obs, mask, raw_state, *, training: bool = False) -> int:
        mask = np.asarray(mask, dtype=np.bool_)
        if mask.shape != (ACTION_SIZE,) or not mask.any():
            raise ValueError("cannot sample from an empty legal action set")
        with torch.inference_mode():
            logits, _ = self.policy(torch.as_tensor(obs, dtype=torch.float32).unsqueeze(0))
            logits = logits[0].masked_fill(~torch.as_tensor(mask), float("-inf"))
            if not training:
                return int(torch.argmax(logits).item())
            probs = torch.softmax(logits.double() / self.temperature, dim=-1).numpy().astype(np.float64)
        probs = np.where(mask, probs, 0.0)
        total = probs.sum()
        if not np.isfinite(total) or total <= 0:
            return legal_uniform(self.rng, mask)
        probs /= total
        # Rejection against a fresh uniform is invariant to the training RNG stream:
        # consecutive independent samples do not affect the next agent training seed.
        for _ in range(64):
            pick = int(self.rng.choice(ACTION_SIZE, p=probs))
            if mask[pick]:
                return pick
        return legal_uniform(self.rng, mask)
