"""Evaluate one frozen policy with independent sessions per quote, balanced sides and CI."""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import torch

from kards_train.env.http_client import KardsHttpClient
from kards_train.env.kards_env import KardsGymEnv
from kards_train.env.opponents import FrozenModelOpponent, RandomLegalOpponent, RuleOpponent


def wilson_interval(successes: int, total: int, confidence: float = 0.95) -> list[float]:
    if total < 1 or not 0 <= successes <= total or not 0 < confidence < 1:
        return [float("nan"), float("nan")]
    # Cornish-Fisher expansion avoids another dependency when reporting confidence intervals.
    z = _normal_quantile((1 + confidence) / 2)
    p = successes / total
    denominator = 1 + z * z / total
    midpoint = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return [max(0.0, midpoint - half), min(1.0, midpoint + half)]


def _normal_quantile(p: float) -> float:
    lo, hi = -8.0, 8.0
    for _ in range(55):
        mid = (lo + hi) / 2
        if 0.5 * (1 + math.erf(mid / math.sqrt(2))) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _policy_opponent(kind: str, cfg: dict, seed: int, epoch: int):
    from kards_train.agents.mlp_policy import load_policy
    if kind == "random":
        return RandomLegalOpponent(seed)
    if kind == "rule":
        return RuleOpponent(seed)
    if kind.startswith("initial:"):
        from kards_train.agents.mlp_policy import initial_policy
        frozen = initial_policy(int(kind.split(":", 1)[1])).eval().requires_grad_(False)
        opponent = FrozenModelOpponent.__new__(FrozenModelOpponent)
        opponent.policy = frozen
        opponent.temperature = float(cfg.get("opponent_temperature", 1))
        opponent.rng = np.random.Generator(np.random.PCG64(seed))
        return opponent
    if kind.startswith("checkpoint:"):
        return FrozenModelOpponent(kind.split(":", 1)[1], temperature=float(cfg.get("opponent_temperature", 1)),
                                   device="cpu", seed=seed)
    if kind == "selfplay":
        return FrozenModelOpponent(cfg["selfplay_checkpoint_epoch"][str(epoch)], seed=seed)
    raise ValueError(f"unsupported evaluation opponent {kind!r}")


def _act_greedy(policy, env: KardsGymEnv) -> int:
    with torch.inference_mode():
        logits, _ = policy(torch.as_tensor(env.obs).unsqueeze(0), torch.as_tensor(env.action_mask).unsqueeze(0))
        action = int(logits[0].argmax().item())
        if not env.action_mask[action]:
            raise RuntimeError("greedy action is illegal")
    return action


def evaluate_policy(policy, client: KardsHttpClient, cfg: dict, *, path=None, games: int = 20,
                    opponents=None, swap_sides: bool = False, seed: int = 500000, executor=None,
                    should_stop=None, epoch_paths=None) -> dict:
    """Evaluate terminal outcomes only and include masks/illegal/truncated audit counts."""
    if games < 1:
        raise ValueError("evaluation games must be positive")
    if should_stop is None:
        should_stop = lambda: False
    opponents = list(opponents or ["random", "rule"])
    if not opponents:
        raise ValueError("provide at least one evaluation opponent")
    # The evaluator must never mutate the device of the training model passed by PPOTrainer.
    policy = policy.eval()
    lock = threading.Lock()
    jobs = []
    for oi, kind in enumerate(opponents):
        epoch = int(kind.split(":", 1)[1]) if kind.startswith(("epoch:", "selfplay:")) else 0
        resolved = kind
        if kind.startswith(("epoch:", "selfplay:")):
            resolved = "selfplay"
            cfg = dict(cfg)
            cfg["selfplay_checkpoint_epoch"] = next((v for k, v in (epoch_paths or {}).items()
                                                      if k == epoch or k.startswith(f"epoch-{epoch:08d}-")), None)
            if cfg["selfplay_checkpoint_epoch"] is None:
                raise ValueError(f"no frozen checkpoint for epoch {epoch}")
        for game_i in range(games):
            # Exactly balanced even N alters side smoothly: Left, Right, Right, Left, ...
            # while remaining reproducible for an even eval game count, including updates.
            side = "Left" if not swap_sides or (game_i + game_i // 2) % 2 == 0 else "Right"
            jobs.append((oi, game_i, resolved, epoch, side))
    observed_sids = set()
    # The original C# simulator mutates an unguarded session dictionary on POST /games.
    # Serialize only that creation call while allowing independent games to step in parallel.
    create_guard = threading.Lock()

    def run_job(job):
        if should_stop():
            return None
        oi, game_i, kind, ep, side = job
        # A separate env and seed per worker job, including the frozen-opponent inference stream.
        job_seed = int.from_bytes(__import__("hashlib").sha256(f"{seed}:{oi}:{game_i}".encode()).digest()[:8], "little") & (2**31 - 1)
        env = KardsGymEnv(client, left_deck=cfg["left_deck"], right_deck=cfg["right_deck"],
                          opponent=_policy_opponent(kind, cfg, job_seed, ep), seed=job_seed,
                          max_steps=cfg["max_steps_per_episode"], max_opponent_steps=cfg["max_opponent_steps"],
                          train_side=side)
        env.illegal_action_count = 0
        decision_ns = 0.0
        decision_seconds = 0.0
        decisions = submitted = 0
        started = time.perf_counter()
        protocol_error = None
        try:
            with create_guard:
                obs, info = env.reset()
            sid = info["session_id"]
            with lock:
                if sid in observed_sids:
                    raise RuntimeError("simulator returned a duplicate evaluation sessionId")
                observed_sids.add(sid)
            while True:
                if should_stop():
                    return None
                mask = info["action_mask"]
                t0 = time.perf_counter_ns()
                action = _act_greedy(policy, env)
                decision_seconds = (time.perf_counter_ns() - t0) / 1e9
                decisions += 1
                before = env.steps
                obs, reward, done, truncated, info = env.step(action)
                submitted += env.steps - before
                if truncated or done:
                    break
            decision_ns /= decisions
            terminal = done and not truncated
            result = {"winner": info.get("winner") if terminal else None, "reward": reward,
                      "win": int(terminal and reward > 0), "draw": int(terminal and reward == 0),
                      "loss": int(terminal and reward < 0), "steps": env.steps + env.opponent_steps,
                      "side": side, "seed": job_seed, "opponent": kind, "eval_slot": oi,
                      "terminal": terminal, "truncated": truncated, "illegal_action_count": env.illegal_action_count,
                      "server_illegal": (info["raw_state"].get("stats") or {}).get("illegal", 0) if terminal else 0,
                      "decision_seconds": decision_seconds, "decisions": decisions,
                      "wall_seconds": time.perf_counter() - started, "submitted": submitted,
                      "truncation_reason": info.get("truncation_reason")}
        except Exception as exc:
            protocol_error = f"{type(exc).__name__}: {exc}"
            decision_ns /= max(1, decisions)
            result = {"winner": None, "reward": 0.0, "win": 0, "draw": 0, "loss": 0,
                      "steps": env.steps + env.opponent_steps, "side": side, "seed": job_seed, "opponent": kind,
                      "eval_slot": oi, "terminal": False, "truncated": True, "illegal_action_count": env.illegal_action_count,
                      "server_illegal": 0, "decision_seconds": decision_ns * 1e-9, "decisions": decisions,
                      "wall_seconds": time.perf_counter() - started, "submitted": submitted,
                      "truncation_reason": "protocol_error", "error": protocol_error}
        finally:
            env.close()
        return result

    pool = executor or ThreadPoolExecutor(max_workers=min(int(cfg.get("eval_workers", 4)), len(jobs)))
    rows = []
    try:
        futures = [pool.submit(run_job, j) for j in jobs]
        for f in futures:
            row = f.result()
            if row is not None:
                rows.append(row)
    finally:
        if executor is None:
            pool.shutdown(wait=True)
    if should_stop():
        return {"interrupted": True, "per_opponent": {}}
    grouped = {}
    per = {}
    labels = []
    for job, row in zip(jobs, rows):
        oi, game_i, kind, ep, side = job
        label = kind
        labels.append((oi, label))
        per.setdefault(label, {})
        grouped.setdefault(label, []).append(row)
    for label in sorted(set(labels), key=lambda p: p[0]):
        rs = grouped[label[1]]
        n = len(rs)
        w = sum(r["win"] for r in rs)
        per[label[1]].update({"games": n, "wins": w, "draws": sum(r["draw"] for r in rs),
                         "losses": sum(r["loss"] for r in rs), "drawrate": sum(r["draw"] for r in rs) / n, "winrate": w / n,
                         "winrate_ci95": wilson_interval(w, n), "avg_steps": sum(r["steps"] for r in rs) / n,
                         "truncated": sum(r["truncated"] for r in rs),
                         "illegal_action_count": sum(r["illegal_action_count"] + r["server_illegal"] for r in rs),
                         "avg_decision_ms": 1000 * sum(r["decision_seconds"] for r in rs) / max(1, sum(r["decisions"] for r in rs)),
                         "decisions": sum(r["decisions"] for r in rs), "submitted": sum(r["submitted"] for r in rs)})
        for side in ("Left", "Right"):
            srs = [r for r in rs if r["side"] == side]
            if srs:
                sw = sum(r["win"] for r in srs)
                per[label[1]][f"side_{side}"] = {"games": len(srs), "wins": sw, "winrate": sw / len(srs),
                                                  "winrate_ci95": wilson_interval(sw, len(srs)), "avg_steps": sum(r["steps"] for r in srs) / len(srs)}
    n = len(rows)
    w = sum(r["win"] for r in rows)
    return {"games": n, "wins": w, "draws": sum(r["draw"] for r in rows), "losses": sum(r["loss"] for r in rows),
            "winrate": w / n, "drawrate": sum(r["draw"] for r in rows) / n, "winrate_ci95": wilson_interval(w, n),
            "avg_steps": sum(r["steps"] for r in rows) / n, "avg_decision_ms": 1000 * sum(r["decision_seconds"] for r in rows) / max(1, sum(r["decisions"] for r in rows)),
            "truncated": sum(r["truncated"] for r in rows), "illegal_action_count": sum(r["illegal_action_count"] + r["server_illegal"] for r in rows),
            "model": str(Path(path).resolve()) if path else None,
            "deck_config": {"left_deck": cfg["left_deck"], "right_deck": cfg["right_deck"], "swap_sides": bool(swap_sides)},
            "eval_seed": seed, "per_opponent": per, "games_records": rows}
