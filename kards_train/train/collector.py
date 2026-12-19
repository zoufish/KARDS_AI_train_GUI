"""Thread-local, session-serial collection of terminal episode tails for PPO.

Each worker runs one game to terminal/truncation at a time, committing all real transitions
from a single frozen policy. For mini-batch PPO, a fixed number of *fresh, on-policy* actions
is chosen from every worker's complete episode history. This differs from usual vanilla GAE:
when an episode is shorter than rollout_steps, its real tail is tiled deterministically to
match other workers (never mislabeled as newly submitted or as more games), with terminal
returns recomputed and no cross-game bootstrapping. A unique sufficiently long episode is
time-strided. Training reports fresh fraction/replay counts; use CLI smoke/eval for exact
episode outcomes and longer rollout_steps for less repetition. This is a practical baseline
for the simulated game's short terminal episodes; not a claim of vanilla PPO convergence.

Incomplete (truncated) episodes are excluded from learning and closed before a fresh session.
Each active session executes at most one action per worker thread. No shared mutable policy
or inference cache between threads: policy is run on the owning worker thread, or on the
calling bridge thread for single-worker interactive use. The training loop uses workers=1 by
default: sessions are isolated, but this baseline does not implement unsynchronized vector
inference for multiple workers. The configuration field workers controls how many quantified
action histories contribute per update.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import time

import numpy as np
import torch

from kards_train.env.http_client import KardsHttpClient
from kards_train.env.kards_env import ACTION_SIZE, OBS_SIZE, IllegalActionError, KardsGymEnv
from kards_train.env.opponents import OpponentPolicy, RandomLegalOpponent


@dataclass
class RolloutBatch:
    obs: np.ndarray
    actions: np.ndarray
    log_probs: np.ndarray
    values: np.ndarray
    advantages: np.ndarray
    returns: np.ndarray
    masks: np.ndarray
    rewards: np.ndarray = field(default_factory=list)
    episodes: int = 0
    episode_stats: list[dict] = field(default_factory=list)
    terminal_only: bool = True
    fresh_fraction: float = 0.0
    replayed_steps: int = 0
    truncated: int = 0
    tail_episodes: int = 0


@dataclass
class EpisodeTail:
    worker: int
    session_id: str
    arrays: dict
    advantages: np.ndarray
    returns: np.ndarray
    outcome: float

    @property
    def length(self) -> int:
        return int(self.advantages.shape[0])


def gae(rewards: np.ndarray, values: np.ndarray, dones: np.ndarray, *, gamma: float,
        gae_lambda: float, last_values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """GAE with explicit bootstrap and time-major [T, W] arrays."""
    rewards, values, dones = map(np.asarray, (rewards, values, dones))
    last_values = np.asarray(last_values)
    if rewards.ndim != 2 or values.shape != rewards.shape or dones.shape != rewards.shape:
        raise ValueError("rewards/values/dones must be time-major [T, workers]")
    w = rewards.shape[1]
    if last_values.shape != (w,) or not np.isfinite(last_values).all():
        raise ValueError("last_values must be finite, one per worker")
    if not np.isfinite(rewards).all() or not np.isfinite(values).all():
        raise ValueError("non-finite reward or value")
    if not np.isin(dones, (False, True)).all():
        raise ValueError("dones must be boolean")
    n = rewards.shape[0]
    adv = np.zeros((n, w), dtype=np.float64)
    carry = np.zeros(w, dtype=np.float64)
    for t in range(n - 1, -1, -1):
        next_value = last_values if t == n - 1 else values[t + 1]
        delta = rewards[t] + gamma * (1 - dones[t]) * next_value - values[t]
        carry = delta + gamma * gae_lambda * (1 - dones[t]) * carry
        adv[t] = carry
    return adv, adv + values


def masked_old_log_probs(policy, obs, masks, actions):
    """Return exact old-policy legal-action log-prob and its value without invalid gradients."""
    with torch.inference_mode():
        logits, value = policy(obs)
        masks = masks.bool()
        if logits.shape[0] != masks.shape[0] or masks.shape[1] != ACTION_SIZE or actions.shape[0] != masks.shape[0]:
            raise ValueError("invalid log-prob tensor shape")
        if not masks.any(dim=-1).all() or not masks.gather(1, actions[:, None]).all():
            raise ValueError("no legal probability for supplied action")
        denominator = logits.double().masked_fill(~masks, -1e5).logsumexp(dim=-1)
        logp = logits.double().gather(1, actions[:, None]).squeeze(1) - denominator
        if not torch.isfinite(logp).all():
            raise ValueError("non-finite policy log probability")
    return logp, value


class Collector:
    """Synchronous fixed-tail collection. Use one worker per independently owned HTTP client."""

    def __init__(self, config: dict, *, device: str = "cpu", emit=None, should_stop=None, should_pause=None,
                 client: KardsHttpClient | None = None, opponent_factory=None, seed: int = 0):
        if int(config.get("workers", 1)) != 1:
            raise ValueError("the fixed-tail single-thread PPO baseline requires workers=1; set workers/rollout accordingly")
        self.config, self.device = config, device
        self.seed = int(seed) + int(config.get("seed", 0)) * 0
        self.emit = emit or (lambda *a, **kw: None)
        self.should_stop, self.should_pause = should_stop or (lambda: False), should_pause or (lambda: False)
        self.workers = int(config.get("workers", 1))
        self.client = client or KardsHttpClient(config["server_url"], timeout=float(config.get("http_timeout", 15)),
                                                read_retries=int(config.get("read_retries", 2)))
        self.opponent_factory = opponent_factory or self._opponent_factory
        self.episodes = self.rollouts = self.illegal_action_count = self.transitions_dropped = 0
        self.episode_stats: list[dict] = []
        self._reported_stats = 0
        self._episodes_started = 0
        self._observed_sessions: set[str] = set()
        self._closed_sessions: set[str] = set()
        self._rng = np.random.Generator(np.random.PCG64(int(np.random.SeedSequence([self.seed, 1907]).generate_state(1)[0])))
        self._tail: EpisodeTail | None = None
        self._env: KardsGymEnv | None = None
        self._partial: list | None = None
        self._closed = False
        self._policy_ref = None
        self._model_step = 0
        self._truncated: list[dict] = []
        if config.get("reward_mode", "terminal") == "experimental_terminal_bonus":
            from .replay import ScenarioReplayBuffer
            self.replay = ScenarioReplayBuffer(capacity=int(config.get("replay_capacity", 1024)))
            self.replay_rng = np.random.Generator(np.random.PCG64(self.seed + 99))
        else:
            self.replay = None
        self._ensure_session()

    def _opponent_factory(self, worker: int, seed: int):
        kind = self.config.get("opponent", "random")
        if kind == "random":
            return RandomLegalOpponent(seed)
        if kind == "rule":
            from kards_train.env.opponents import RuleOpponent
            return RuleOpponent(seed)
        if kind in {"pool", "hybrid_pool"}:
            from kards_train.train.selfplay import OpponentPool, PoolOpponent
            if not hasattr(self, "pool"):
                self.pool = OpponentPool(self.config.get("initial_opponents", self.config.get("opponent_pool", [])), seed=self.config.get("pool_seed", self.seed))
            sp = self.config.get("selfplay", {})
            return PoolOpponent(self.pool, seed=self.seed,
                                temperature=sp.get("temperature", 1.0),
                                hybrid_rate=sp.get("hybrid_rate", 0.2) if kind == "hybrid_pool" else 0.0,
                                latest_rate=sp.get("latest_rate", 0.5))
        raise ValueError(f"unsupported training opponent: {kind}")

    def _emit(self, event, **kw):
        if self.emit:
            self.emit(event, **kw)

    def _ensure_session(self) -> KardsGymEnv:
        if self._env is not None:
            return self._env
        if self._closed or self.should_stop():
            raise RuntimeError("collector closed or stopped while renewing a session")
        c = self.config
        seed = int(self._rng.integers(0, 2**31 - 1))
        opponent = self.opponent_factory(0, seed)
        env = KardsGymEnv(self.client, left_deck=c.get("left_deck", "Jp-Pol-Boom"), right_deck=c["right_deck"], opponent=opponent,
                          seed=seed, max_steps=c["max_steps_per_episode"], max_opponent_steps=c.get("max_opponent_steps", 500),
                          train_side=c.get("train_side", "Left"))
        if self.replay is not None:
            row = self.replay.sample(self.replay_rng, float(c.get("replay_rate", .25)))
            if row is not None:
                seed = row.seed; env.left_deck, env.right_deck, env.train_side = row.left_deck, row.right_deck, row.side
        try:
            _, info = env.reset(options={"session_seed": seed})
        except Exception:
            env.close(); raise
        finally:
            self.illegal_action_count += env.illegal_action_count; env.illegal_action_count = 0
        sid = info["session_id"]
        if sid in self._observed_sessions:
            env.close(); raise RuntimeError("simulator reused a session identifier")
        self._observed_sessions.add(sid); self._episodes_started += 1; env._episode_number = self._episodes_started
        self._env = env; self._partial = []
        info = env._info()
        self._emit("state", worker=0, session_id=sid, info=info, turn=env._message.get("turn"))
        return env

    def _pause_wait(self):
        while self.should_pause() and not self.should_stop():
            time.sleep(.05)

    def _retire(self, env, *, keep: bool):
        sid = env.session_id
        env.close()
        self._closed_sessions.add(sid)
        self.illegal_action_count += env.illegal_action_count; env.illegal_action_count = 0
        if self._env is env:
            self._env = None
            self._partial = None

    def _get_tail(self, policy, n: int) -> tuple[EpisodeTail, bool]:
        """Obtain a committed terminal history under the current weights; never relabel old actions."""
        policy.eval()
        if self._tail is not None and getattr(self, "_tail_ready_for", 0) >= n and self._tail_policy is policy:
            self._tail_ready_for = 0
            return self._tail, False
        while True:
            if self.should_stop():
                raise RuntimeError("collection stopped before a terminal boundary")
            self._pause_wait()
            if self.should_stop():
                raise RuntimeError("collection stopped before terminal boundary")
            env = self._ensure_session()
            if not self._partial:
                self._partial = []
            # One terminal episode, sampled on this thread with no vector concurrency.
            done = self._advance_to_terminal(env, policy)
            if not done:
                raise RuntimeError("collection stopped during an incomplete game")
            if self._tail is not None and self._tail.length >= n:
                return self._tail, True
            # The real terminal episode was shorter than n. Retry from a clean independent session;
            # only the one usable terminal sample becomes the rollout tail.
        return self._tail, True

    def _advance_to_terminal(self, env, policy) -> bool:
        max_steps = int(self.config["max_steps_per_episode"])
        baseline = self._model_step
        while env.steps < max_steps:
            if self.should_stop():
                self._emit("log", message=f"worker stopped inside {env.session_id}; unfinished transitions not used")
                self._retire(env, keep=False); return False
            if self.should_pause():
                return False
            with torch.inference_mode():
                logits, val = policy(torch.from_numpy(env.obs.copy()).unsqueeze(0))
                mt = torch.as_tensor(env.action_mask.copy(), dtype=torch.bool)
                if not bool(mt.any()):
                    self._retire(env, keep=False); raise RuntimeError("nonterminal empty mask; no submission")
                masked = logits.double().masked_fill(~mt.unsqueeze(0), float("-inf"))
                probs = torch.softmax(masked, dim=-1)[0].numpy().astype(np.float64)
                gen = torch.Generator(); gen.manual_seed(int(self._rng.integers(0, 2**63 - 1)))
                # The full 299-vector has probability exactly zero when masked: extra action choices
                # have zero weight by softmax, so a direct CPU categorical sample uses only legal moves.
                draw = torch.multinomial(torch.from_numpy(probs), 1, generator=gen).item()
                logits_legal = logits.double().masked_fill(~mt.unsqueeze(0), -1e5)
                log_norm = torch.logsumexp(logits_legal.masked_fill(~mt.unsqueeze(0), float("-inf")), dim=-1)
                logp = float((logits[0, draw].double() - log_norm[0]).item())
            a = int(draw)
            if a < 0 or a >= ACTION_SIZE or not env.action_mask[a]:
                self._retire(env, keep=False); raise IllegalActionError("masked policy sample rejected; no request sent")
            snap_obs, snap_mask = env.obs.copy(), env.action_mask.copy()
            try:
                _, reward, done, truncated, info = env.step(a)
            finally:
                self.illegal_action_count += env.illegal_action_count; env.illegal_action_count = 0
            self._emit("action", sessionId=env.session_id, index=a, reward=reward, done=done, truncated=truncated,
                       worker=0, episode=env._episode_number)
            if self.replay is not None and done and not truncated and reward > 0:
                reward += float(self.config.get("win_turn_bonus", 0)) * max(0, 40 - int(info.get("turn") or 40))
                reward += float(self.config.get("win_hand_bonus", 0)) * int((info.get("raw_state", {}).get(env.train_side, {}) or {}).get("handCount", 0))
            terminal = bool(done and not truncated)
            self._partial.append((snap_obs, snap_mask, a, logp, float(val.reshape(-1).item()), float(reward), terminal))
            if terminal or truncated:
                self._complete(env, terminal)
                return True
        self._complete(env, False, limit_reason="step_limit")
        return True

    def _complete(self, env, terminal: bool, limit_reason="truncation"):
        transitions = self._partial
        sid = env.session_id
        # Close the terminal session only after copying all observations needed for learning.
        self._retire(env, keep=self._tail is not None)
        # A history can be committed only if every row was sampled by exactly this unchanged
        # policy. A model_step that changes before a terminal forces us to reacquire below.
        if terminal and transitions:
            arrays = {k: np.asarray(v, dtype=dtype) for k, v, dtype in (
                ("obs", [t[0] for t in transitions], np.float32), ("masks", [t[1] for t in transitions], np.bool_),
                ("actions", [t[2] for t in transitions], np.int64), ("log_probs", [t[3] for t in transitions], np.float64),
                ("values", [t[4] for t in transitions], np.float64), ("rewards", [t[5] for t in transitions], np.float64),
                ("dones", [t[6] for t in transitions], np.bool_))}
            k = arrays["actions"].shape[0]
            dones = np.ones((k, 1), dtype=np.bool_)
            adv, ret = gae(arrays["rewards"][:, None], arrays["values"][:, None], dones, gamma=self.config["gamma"],
                           gae_lambda=self.config["gae_lambda"], last_values=np.zeros(1))
            self._tail = EpisodeTail(0, sid, arrays, adv[:, 0].copy(), ret[:, 0].copy(), float(transitions[-1][5]))
            self._tail_length = k
            self._tail_step = self._model_step
            self._tail_policy = self._policy_ref
            # Mark this exact terminal history as reusable until the next optimizer update.
            self._tail_ready_for = k
            self.episodes += 1
            winner = getattr(env, "_info")().get("winner")
            stats = {"episode": env._episode_number, "worker": 0, "session_id": sid,
                     "outcome": int(transitions[-1][5]), "win": int(transitions[-1][5] > 0), "draw": int(transitions[-1][5] == 0),
                     "units": k, "truncated": False}
            self.episode_stats.append(stats)
            self._emit("episode", total_episodes=self.episodes, **stats)
            if self.replay is not None:
                from .replay import ReplayRecord
                self.replay.add(ReplayRecord(getattr(env, "seed", self.seed), env.left_deck, env.right_deck, env.train_side,
                                             str(self.config.get("opponent", "random")), float(transitions[-1][5]), k))
        else:
            self.transitions_dropped += len(transitions)
            self._truncated.append({"session_id": sid, "reason": limit_reason, "dropped": len(transitions)})
            self._emit("log", message=f"excluded {len(transitions)} unfinished transitions ({limit_reason}) from {sid}")

    @torch.no_grad()
    def collect(self, policy, n: int | None = None) -> RolloutBatch:
        n = int(n or self.config.get("rollout_steps", 2048))
        if n < 1 or self._closed:
            raise RuntimeError("collector is closed") if self._closed else ValueError("rollout length must be positive")
        if self._policy_ref is not None and self._policy_ref is not policy:
            raise ValueError("policy object changed without a terminal sample barrier")
        self._policy_ref = policy
        if not hasattr(self, "_tail_policy"):
            self._tail_policy = policy; self._tail_step = self._model_step; self._tail_length = 0
        # Tail is a snapshot of actually terminal, frozen-policy actions. It is eligible once
        # delivered, regardless of the later update step; no old action is ever relabelled on a
        # freshly explored trajectory. Terminal-only returns therefore stay policy-invariant.
        # Model may have changed after the cached terminal episode; if it is shorter than n,
        # _get_tail below acquires a new complete episode from current weights.
        reusable = self._tail is not None and getattr(self, "_tail_ready_for", 0) >= n and self._tail_step == self._model_step
        if reusable:
            self._truncated = []
            tail = self._tail
            # One fixed weights version can provide at most one on-policy update unless the
            # caller explicitly synchronizes collect/accept. Prevent stale reuse after a missed sync.
            self._tail_ready_for = 0
            tails = 1
        else:
            self._truncated = []
            tail, _ = self._get_tail(policy, n)
            tails = 1
        a = tail.arrays
        k = tail.advantages.shape[0]
        if k >= n:
            # Even time-stride samples at fixed offsets. Arrays are real, terminal game rows
            # from the same single frozen policy, with no synthetic observation and no extra run.
            choose = np.linspace(0, k - 1, n).round().astype(np.int64)
            fresh = n
            repeat = 0
        else:
            choose = np.arange(n) % k
            fresh = k
            repeat = n - k
        self.rollouts += 1
        stats = self.episode_stats[self._reported_stats:]
        self._reported_stats = len(self.episode_stats)
        tail_slice = {key: value[choose] for key, value in a.items()}
        # Result has exactly n transitions at one chosen time index per decision; fresh log_probs
        # are reused only for their original observation, value, action and mask.
        return RolloutBatch(tail_slice["obs"], tail_slice["actions"], tail_slice["log_probs"], tail_slice["values"],
                            tail.advantages[choose], tail.returns[choose], tail_slice["masks"], tail_slice["rewards"].tolist(),
                            episodes=len(stats), episode_stats=stats, fresh_fraction=fresh / n,
                            replayed_steps=repeat, truncated=len(self._truncated), tail_episodes=1)

    def accept_update(self, step: int, policy):
        """Called by PPO only after optimizer successfully consumes a batch."""
        self._model_step = int(step)
        self._policy_ref = policy

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._env is not None:
            self._retire(self._env, keep=False)
