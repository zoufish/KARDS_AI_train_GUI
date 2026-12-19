"""Gymnasium protocol, policy-relative rewards, and fail-closed action masking."""

from __future__ import annotations

import random
from typing import Any

import gymnasium as gym
import numpy as np
from gymnasium import spaces

from .http_client import KardsHttpClient
from . import opponents as _opponents
from .opponents import OpponentPolicy, RandomLegalOpponent

OBS_SIZE, ACTION_SIZE = 204, 299
ACTION_GROUPS = _opponents.ACTION_GROUPS


class IllegalActionError(ValueError):
    """The agent proposed an illegal action. It was never sent to the simulator."""


def _field(obj: dict, *names, default=None):
    """Resolve each field separately. Accept both lowerCamelCase and PascalCase."""
    for name in names:
        if name in obj:
            return obj[name]
        camel = name[:1].lower() + name[1:]
        pascal = name[:1].upper() + name[1:]
        if camel in obj:
            return obj[camel]
        if pascal in obj:
            return obj[pascal]
        # Tolerate common .NET serialization spellings (SourceID, etc.).
        initialisms = {"sessionId": "sessionID", "session_id": "SessionID"}
        if (variant := initialisms.get(name)) in obj:
            return obj[variant]
    return default


# Avoid circular imports by locating the small field/group helpers in one place.
from . import opponents as _opponents
_opponents._field = _field


def normalize_message(data: dict) -> dict:
    """Return a version-independent, self-contained view of an HTTP response."""
    raw = _field(data, "raw_state")
    source = raw if raw is not None else (_field(data, "obs") if isinstance(_field(data, "obs"), dict) else data)
    sid = _field(source, "session_id", "sessionId")
    if sid is None:
        sid = _field(data, "session_id", "sessionId")
    def get(key, *aliases, default=None):
        value = _field(source, key, *aliases, default=None)
        return _field(data, key, *aliases) if value is None and source is not data else value

    indices = _field(source, "legal_indices", "legalIndices")
    actions = _field(source, "legal_actions", "legalActions")
    indices = _field(data, "legal_indices", "legalIndices") if indices is None else indices
    actions = _field(data, "legal_actions", "legalActions") if actions is None else actions
    mask = _field(source, "action_mask", "actionMask", "mask")
    mask = _field(data, "action_mask", "actionMask", "mask") if mask is None else mask

    obs = _field(data, "observation")
    embedded = _field(data, "obs")
    inline_state = _field(data, "state")
    if obs is None and isinstance(embedded, dict) and inline_state is None:
        obs = embedded
    normalized = {
        "session_id": sid, "raw_state": source,
        "state": (([float(x) for x in obs["state"]] if "state" in obs else obs) if isinstance(obs, dict) else (obs if obs is not None else get("state", "observation"))),
        "legal_indices": indices, "legal_actions": actions, "mask": mask, "action_mask": mask if mask is not None else None,
        "done": get("done", "terminated", default=None), "winner": get("winner"),
        "reward": _field(data, "reward"), "ok": _field(source, "ok"),
        "applied": _field(data, "applied"), "turn": get("turn"),
        "current_side": get("current_side", "currentSide"),
    }
    if isinstance(obs, dict):
        # Live step envelope: {ok, applied, reward, obs:{...frame...}, done}. Its outer
        # done/reward belong to the game; obs supplies state, mask and currentSide.
        for key, aliases in (("session_id", ("session_id", "sessionId")), ("done", ("done", "terminated")),
                             ("winner", ("winner",)), ("current_side", ("current_side", "currentSide")),
                             ("legal_indices", ("legal_indices", "legalIndices")),
                             ("legal_actions", ("legal_actions", "legalActions")),
                             ("mask", ("mask", "action_mask", "actionMask")), ("turn", ("turn",))):
            value = _field(obs, *aliases)
            if value is not None:
                normalized[key] = value
        # For {"ok", "applied", "obs", "done"} the outer done is the canonical terminal
        # outcome; the optional nested done/winner can retain a pre-terminal summary.
        outer_done = _field(data, "done", "terminated")
        if outer_done is not None:
            normalized["done"] = outer_done
        normalized["raw_state"] = obs
        normalized["action_mask"] = normalized["mask"]
        if normalized["turn"] is None:
            normalized["turn"] = _field(data, "turn")
        if normalized["winner"] is None:
            normalized["winner"] = _field(data, "winner")
        if normalized["done"] is True:
            # The actual root wrapper can report terminal while nested frame drops
            # the optional stats/cast-shaped legal list. A terminal game has no legal choices.
            normalized["mask"] = np.zeros(ACTION_SIZE, dtype=np.bool_) if normalized["mask"] is not None else None
            normalized["legal_indices"] = [] if normalized["legal_indices"] is not None else None
            if normalized["winner"] in (None, "None"):
                # Terminal envelope's winner must be a real side; do not invent a draw.
                raise ValueError("terminal step response is missing a concrete winner or Draw")
            normalized["action_mask"] = normalized["mask"]
    if sid is not None and (not isinstance(sid, str) or not sid):
        raise ValueError(f"invalid session id: {sid!r}")
    return normalized


def make_action_mask(message: dict) -> tuple[np.ndarray, list[int]]:
    """Validate the server pair, or derive it from legal indices if omitted."""
    mask = np.zeros(ACTION_SIZE, dtype=np.bool_)
    expected = None
    indices = message.get("legal_indices")
    if indices is not None:
        legal_indices = list(indices)
        legal_indices.sort()
        valid = len(legal_indices) == len(set(legal_indices))
        for idx in legal_indices:
            if type(idx) is not int or not 0 <= idx < ACTION_SIZE:
                valid = False
        if not valid:
            raise ValueError("legal indices must be unique integers in [0, 298]")
        expected = np.zeros(ACTION_SIZE, dtype=np.bool_)
        for idx in legal_indices:
            expected[idx] = True
    # The compact live protocol returns legalIndices but omits actionMask; the mask normalizer
    # also accepts actionMask directly for create_game / legacy payloads.
    supplied = message.get("mask")
    if supplied is None:
        primary = message.get("action_mask")
        supplied = message.get("actionMask") if primary is None else primary
    if supplied is not None:
        if isinstance(supplied, dict):
            supplied = _field(supplied, "mask", "action_mask", "actionMask")
        if not isinstance(supplied, (list, tuple, np.ndarray)):
            raise ValueError("action mask must be an array")
        if len(supplied) != ACTION_SIZE:
            raise ValueError("action mask must have 299 entries")
        mask = np.zeros(ACTION_SIZE, dtype=np.bool_)
        for idx, bit in enumerate(supplied):
            if type(bit) is bool:
                mask[idx] = bit
            elif bit == 0:
                pass
            elif bit == 1:
                mask[idx] = True
            else:
                raise ValueError("action mask entries must be binary")
    elif expected is not None:
        mask = expected
    elif message.get("legal_actions") is not None:
        raise ValueError("missing index mapping for legal actions")
    if expected is not None and not np.array_equal(mask, expected):
        raise ValueError("server mask and legal indices disagree")
    if message.get("done") is True and mask.any():
        raise ValueError("terminal state has legal actions")
    return mask, [int(i) for i in np.flatnonzero(mask)]


def is_terminal(message: dict) -> bool:
    done = message.get("done")
    if not isinstance(done, (bool, np.bool_)):
        raise ValueError("server response has no boolean done/terminated field")
    winner = message.get("winner")
    if done and winner not in (None, "None", "Draw", "Left", "Right"):
        raise ValueError(f"unknown winner: {winner!r}")
    return bool(done)


def reward_for_terminal(winner: Any, side: str | None) -> float:
    if winner in (None, "None", "", "Draw"):
        return 0.0
    if winner not in ("Left", "Right"):
        raise ValueError(f"unknown winner: {winner!r}")
    if side not in ("Left", "Right"):
        raise ValueError("cannot interpret winner without an explicit managed side")
    return 1.0 if winner == side else -1.0


def action_group(message: dict, mask: np.ndarray | None = None) -> str:
    if mask is None:
        mask, _ = make_action_mask(message)
    return _opponents.action_group(message, mask)


def state_summary(raw: dict, *, side: str | None = None, head: dict | None = None) -> dict:
    """Summarize current player's health, hand and support-line count without double-counting."""
    host_side = _field(raw, "current_side")
    own_side = side if side in ("Left", "Right") else host_side
    if not own_side and isinstance(_field(raw, "left"), dict) and isinstance(_field(raw, "right"), dict):
        # Payload views do not carry the actor; caller must pass side if Right acts.
        own_side = "Left"
    left_view = _field(raw, "left")
    right_view = _field(raw, "right")
    if isinstance(left_view, dict) and isinstance(right_view, dict):
        if own_side == "Right":
            own, foe = right_view, left_view
        else:
            own, foe = left_view, right_view
    else:
        own, foe = _field(raw, "player", "current", default={}), _field(raw, "player", "opponent", default={})
    def count(view):
        if not isinstance(view, dict):
            return "N/A"
        # Live views expose arrays as board = support (frontline included) and give
        # handCount/deckCount counters; other versions may provide units/frontline.
        board = _field(view, "board", "support", "units")
        if isinstance(board, (list, tuple)):
            return len(board)
        return "N/A"
    hand = "N/A"
    if isinstance(own, dict):
        for k in ("hand_count", "handCount"):
            val = own.get(k)
            if type(val) is int and val >= 0:
                hand = val
    return {"side": own_side, "health": _field(own, "hq", "health", default="N/A") if isinstance(own, dict) else "N/A",
            "opponent_health": foe.get("hq", "N/A") if isinstance(foe, dict) else "N/A",
            "hand": hand, "units": count(own), "enemy_units": count(foe),
            "credits": own.get("kredits", "N/A") if isinstance(own, dict) else "N/A",
            "turn": _field(raw, "turn", default="N/A")}


class KardsGymEnv(gym.Env):
    """Single-session environment; one reset creates and owns one fresh session.

    Rewards are relative to ``train_side``. Intermediate rewards are zero by default,
    except that any explicit simulator reward (e.g. shaping) can be opted into.
    Truncation (step-limit, interrupted turn, or opponent protocol exception) is
    distinct from a real terminal win/loss/draw. Incomplete training transitions
    should be excluded from PPO by the collector.
    """

    metadata = {"render_modes": []}

    def __init__(self, client: KardsHttpClient, *, left_deck: str = "Jp-Pol-Boom", right_deck: str = "Jp-USA",
                 opponent: OpponentPolicy | None = None, seed: int = 42, max_steps: int = 500,
                 max_opponent_steps: int = 200, train_side: str | None = "Left"):
        if max_steps < 1 or max_opponent_steps < 1:
            raise ValueError("step limits must be positive")
        if train_side not in (None, "Left", "Right"):
            raise ValueError("train_side must be Left, Right or None (both sides)")
        self.client, self.left_deck, self.right_deck = client, left_deck, right_deck
        self.opponent = opponent or RandomLegalOpponent(seed)
        self.seed, self.max_steps, self.max_opponent_steps = int(seed), int(max_steps), max_opponent_steps
        self.train_side = train_side
        self.observation_space = spaces.Box(low=-np.inf, high=np.inf, shape=(OBS_SIZE,), dtype=np.float32)
        self.action_space = spaces.Discrete(ACTION_SIZE)
        self._rng = np.random.default_rng(self.seed)
        self._closed = False
        self._initial_side = None
        self._reset_runtime()

    def _reset_runtime(self):
        self.session_id = None
        self.obs = np.zeros(OBS_SIZE, dtype=np.float32)
        self.raw_state: dict[str, Any] = {}
        self.action_mask = np.zeros(ACTION_SIZE, dtype=np.bool_)
        self.legal_indices: list[int] = []
        self._message: dict = {}
        self._side: str | None = None
        self._done = True
        self._truncated = False
        self.steps = self.opponent_steps = 0
        self.illegal_action_count = 0
        self.decisions = 0
        self.episode_return = 0.0

    @property
    def acting_side(self) -> str | None:
        """Authoritative standalone field (currentSide), never inferred from a heuristic."""
        return self._side

    def _adopt(self, message: dict, *, expected_side: str | None = None) -> None:
        message = normalize_message(message)
        sid = message["session_id"]
        if sid is None:
            if self.session_id is None:
                raise ValueError("create_game response is missing sessionId")
            sid = self.session_id
        if self.session_id is not None and sid != self.session_id:
            raise ValueError("response sessionId does not match this environment")
        self.session_id = sid
        state = message["state"]
        if not isinstance(state, (list, tuple, np.ndarray)) or len(state) != OBS_SIZE:
            raise ValueError("state is not a 204-element vector")
        vector = np.asarray(state, dtype=np.float32).reshape(OBS_SIZE)
        if not np.isfinite(vector).all():
            raise ValueError("observation contains non-finite values")
        side = message["current_side"]
        if side is None and self.train_side == "Right":
            raise ValueError("currentSide is required to distinguish winner and side")
        if side is not None and side not in ("Left", "Right"):
            raise ValueError(f"unknown currentSide: {side!r}")
        new_done = is_terminal(message)
        # Verified live: EndTurn in turn 1 transitions Left -> Right while reporting turn=1.

        self._side = side
        self.obs = vector
        self.raw_state = message["raw_state"]
        self.action_mask, self.legal_indices = make_action_mask(message)
        self._done = new_done
        self._message = message
        if not self._done and not self.legal_indices:
            raise ValueError("non-terminal state has no legal actions")
        self._truncated = False

    def _managed_turn(self) -> bool:
        return self._side == self.train_side if self.train_side is not None else True

    def _info(self, *, illegal: bool = False) -> dict[str, Any]:
        result = {"action_mask": self.action_mask.copy(), "legal_indices": list(self.legal_indices),
                "session_id": self.session_id, "raw_state": self.raw_state, "illegal_action": illegal,
                "acting_side": self._side, "train_side": self.train_side,
                "steps": self.steps, "opponent_steps": self.opponent_steps, "winner": self._message.get("winner"),
                "turn": self._message.get("turn")}
        result["done"] = self._done
        return result
    def _ignore(self): return False

    def _draw_session_seed(self) -> int:
        return int(self._reset_seed if self._reset_seed is not None else self._rng.integers(0, 2**31 - 1))

    def reset(self, *, seed: int | None = None, options: dict | None = None):
        if self._closed:
            raise RuntimeError("environment is closed")
        if seed is not None:
            if isinstance(seed, np.generic):
                seed = int(seed)
            self.seed = gym.utils.seeding.np_random(seed)[0].randint(0, 2**63 - 1).item()
            self._rng = np.random.default_rng(self.seed)
            if hasattr(self.opponent, "seed"):
                self.opponent.seed = self.seed
        self._reset_seed = None
        if not isinstance(options, dict) or not options:
            options = {"session_seed": int(self._rng.integers(0, 2**31 - 1))}
        elif isinstance(options.get("session_seed"), (int, np.integer)) and not isinstance(options["session_seed"], bool):
            options = {"session_seed": int(options["session_seed"])}
        elif isinstance(options.get("training_side"), str) and options["training_side"] in ("Left", "Right"):
            if self.train_side not in (None, options["training_side"]):
                raise ValueError("swap sides requires train_side=None")
            self.train_side = options["training_side"]
            options = {"session_seed": int(options.get("session_seed", self._rng.integers(0, 2**31 - 1)))}
        else:
            raise ValueError("supported reset options: session_seed, or training_side for swap-sides env")
        previous = self.session_id
        self._reset_seed = options["session_seed"]
        self._reset_runtime()
        # The HTTP adapter never reuses server sessions; clear old in-memory state before any read.
        self._reset_seed = options["session_seed"]
        if previous is not None:
            try:
                self.client.close_session(previous)
            except Exception:
                pass
        try:
            session_seed = self._reset_seed
            message = normalize_message(self.client.create_game(session_seed, self.left_deck, self.right_deck))
            self.session_id = message["session_id"]
            self._adopt(message)
            self._side = message["current_side"]
        finally:
            self._reset_seed = None
        # The opening actor comes from currentSide, not from legalActions heuristics.
        self._initial_side = self._side
        if self._done or self._truncated:
            raise ValueError("create_game returned an unusable game")
        if self._side is not None and self._side != "Left":
            raise ValueError("create_game response did not match the known opening actor")
        self._advance_opponents()
        info = self._info()
        info.update({"episode_number": getattr(self, "_episode_number", None), "session_seed": session_seed,
                     "initial_side": self._initial_side, "opponent_side": "Right" if self._initial_side == "Left" else "Left"})
        if self._done:
            reward = reward_for_terminal(self._message["winner"], self.train_side)
            self.episode_return += reward
            info["terminal_reward"] = reward
        return self.obs.copy(), info

    def _advance_opponents(self) -> None:
        self._opponent_rewards: list[float] = []
        self._opponent_moves = 0
        while self.train_side is not None and not self._done and not self._managed_turn():
            if self._opponent_moves >= self.max_opponent_steps:
                self._truncated = True
                break
            actor = self._side
            # Copy both values before inference; frozen agents can be called concurrently.
            action = self.opponent.act(self.obs.copy(), self.action_mask.copy(), self.raw_state)
            if type(action) is not int or not 0 <= action < ACTION_SIZE or not self.action_mask[action]:
                raise ValueError("opponent proposed an illegal action; not submitted")
            message = normalize_message(self.client.step(self.session_id, action))
            self.opponent_steps += 1
            self._opponent_moves += 1
            if message["session_id"] is not None and message["session_id"] != self.session_id:
                raise ValueError("step response sessionId does not match")
            if message.get("ok") is False:
                raise RuntimeError(f"simulator rejected a legal action {action}: {message['raw_state']}")
            self._adopt(message, expected_side=actor)
            if not self._done and self._side != actor:
                self._opponent_rewards.append(0.0)

    def step(self, action: int):
        if self._closed or self.session_id is None or getattr(self, "_initial_side", None) is None:
            raise RuntimeError("call reset before step")
        if self._truncated:
            raise RuntimeError("call reset after truncation")
        if self._done:
            raise RuntimeError("call reset after game ends")
        if self.train_side is not None and not self._managed_turn():
            raise RuntimeError("agent requested step during an opponent turn")
        try:
            index = int(action)
        except (TypeError, ValueError, OverflowError):
            index = -1
        if (isinstance(action, (bool, np.bool_, float, np.floating, str)) or not (0 <= index < ACTION_SIZE)
                or not self.action_mask[index]):
            # Audit the caller's rejected proposal even though no HTTP request is issued.
            self.illegal_action_count += 1
            info = self._info(illegal=True)
            info["terminal_reward"] = 0.0
            raise IllegalActionError(f"illegal action {action!r}; rejected before submit")
        sid, actor = self.session_id, self._side
        self.decisions += 1
        reward = 0.0
        try:
            message = normalize_message(self.client.step(sid, index))
            self.steps += 1
            if message["session_id"] is not None and message["session_id"] != sid:
                raise ValueError("step response sessionId does not match")
            if message.get("ok") is False:
                # A rejected legal action is a protocol/rules inconsistency, not an agent illegal proposal.
                raise RuntimeError(f"simulator rejected a masked legal action {index}: {message['raw_state']}")
            self._adopt(message, expected_side=actor)
            turns = [message["reward"], self._message.get("reward")]
            if self._done and all(isinstance(r, (int, float)) and not isinstance(r, bool) for r in turns):
                reward = reward_for_terminal(self._message["winner"], self.train_side)
            elif not self._done and self._message.get("reward") is not None:
                # The simulator's reward is actor-relative. Convert it before accumulating.
                value = self._message["reward"]
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise ValueError("invalid intermediate reward")
                reward += value
            self._advance_opponents()
        except (ValueError, RuntimeError) as exc:
            # Keep the original sid. Never reset, resubmit or silently continue a possibly mutated game.
            self._truncated = True
            self._run_error = str(exc)
            info = self._info()
            info["truncation_reason"] = "protocol_error"
            info["run_error"] = str(exc)
            self.episode_return += reward
            return self.obs.copy(), reward, False, True, info
        truncated = self._truncated
        if not self._done and self.steps >= self.max_steps:
            truncated = True
        self.episode_return += reward
        info = self._info()
        info["terminal_reward"] = reward if self._done and not truncated else 0.0
        if truncated:
            info["truncation_reason"] = "opponent_step_limit" if not self._done and self.opponent_steps >= self.max_opponent_steps else "step_limit"
        if self._done:
            info["winner"] = self._message["winner"]
        return self.obs.copy(), reward, self._done, truncated, info

    def close(self):
        if not self._closed:
            sid, self.session_id = self.session_id, None
            self._closed = True
            self._done = True
            self._initial_side = None
            self.session_id = None
            self._truncated = True
            if sid is not None:
                try:
                    self.client.close_session(sid)
                except Exception:
                    pass
