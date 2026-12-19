"""Masked PPO baseline with a persistent per-session rollout buffer and checkpoints."""

from __future__ import annotations

from pathlib import Path
import time

import numpy as np
import torch
import torch.nn.functional as F
import yaml

from kards_train.agents.mlp_policy import MLPPolicy, checkpoint_payload, initial_policy, load_policy
from kards_train.env.http_client import KardsHttpClient
from kards_train.env.kards_env import ACTION_SIZE, OBS_SIZE
from .collector import Collector, RolloutBatch


def load_config(path: Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def validate_config(cfg: dict) -> dict:
    required = {"lr", "gamma", "gae_lambda", "clip_eps", "epochs", "minibatch_size",
                "entropy_coef", "value_coef", "max_grad_norm", "rollout_steps",
                "workers", "max_steps_per_episode"}
    missing = required - set(cfg)
    if missing:
        raise ValueError(f"missing training fields: {sorted(missing)}")
    if cfg.get("algorithm", "ppo") != "ppo":
        raise ValueError("only PPO is implemented")
    if cfg.get("reward_mode", "terminal") not in {"terminal", "experimental_terminal_bonus"}:
        raise ValueError("baseline supports terminal or explicitly experimental_terminal_bonus")
    if cfg.get("train_side", "Left") is None:
        raise ValueError("v0.1 supports single-side training; train_side must be Left or Right")
    if any(type(cfg[k]) is not int or cfg[k] <= 0 for k in
           ("epochs", "minibatch_size", "rollout_steps", "workers", "max_steps_per_episode", "max_opponent_steps")):
        raise ValueError("batch/epoch/rollout/worker/step limits must be positive integers")
    if cfg["workers"] != 1:
        raise ValueError("the current fixed-tail single-thread PPO baseline requires workers: 1; eval_workers controls evaluation concurrency")
    if cfg.get("opponent") in {"pool", "hybrid_pool"}:
        raise ValueError("learned frozen-pool training is not enabled in the baseline; evaluate checkpoints with eval --opponents checkpoint:<path> or selfplay:<epoch>")
    if any(not isinstance(cfg.get(k, default), (int, float)) or cfg.get(k, default) < 0
           for k, default in (("entropy_coef", 0), ("value_coef", 0), ("max_grad_norm", 0))):
        raise ValueError("PPO loss coefficients/gradient limit must be non-negative")
    if not 0 <= cfg["gamma"] <= 1 or not 0 <= cfg["gae_lambda"] <= 1 or cfg["lr"] <= 0:
        raise ValueError("gamma/gae_lambda must be in [0,1] and learning rate positive")
    if cfg["clip_eps"] < 0 or cfg.get("target_kl", None) is not None and cfg["target_kl"] <= 0:
        raise ValueError("clip_eps must be nonnegative and target_kl positive")
    if not str(cfg.get("server_url", "")).startswith(("http://", "https://")):
        raise ValueError("server_url must be an absolute http(s) URL")
    return cfg


class PPOTrainer:
    def __init__(self, cfg: dict, output_dir: str | Path, *, emit=None, should_stop=None,
                 should_pause=None, checkpoint: str | Path | None = None, device: str = "auto",
                 client: KardsHttpClient | None = None, opponent_factory=None):
        self.cfg = validate_config(dict(cfg))
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.emit = emit or (lambda *a, **kw: None)
        self.should_stop, self.should_pause = should_stop or (lambda: False), should_pause or (lambda: False)
        self.device = torch.device("cuda" if device in ("auto", "cuda") and torch.cuda.is_available()
                                   else "cpu")
        if device == "cuda" and self.device.type != "cuda":
            raise ValueError("CUDA was requested but is unavailable")
        self.client = client or KardsHttpClient(self.cfg["server_url"], read_retries=self.cfg.get("read_retries", 2))
        # A guard for changed network topology; fail before allocating sessions if malformed.
        health = self.client.health()
        actual = (health.get("stateSize", health.get("state_size")), health.get("actionSize", health.get("action_size")))
        if actual != (OBS_SIZE, ACTION_SIZE):
            raise ValueError(f"simulator contract is {actual}, expected (204,299)")
        self.seed = int(self.cfg.get("seed", 42))
        self.step = 0
        self.history: list[dict] = []
        self.best_eval_winrate = -1.0
        self.episodes = 0
        self.illegal_action_count = 0
        self.opt = None
        if checkpoint:
            self.policy = load_policy(checkpoint, device=str(self.device))
            payload = torch.load(checkpoint, map_location="cpu", weights_only=True)
            if payload["optimizer_step"] != 0 and self.cfg["lr"] == payload.get("config", {}).get("lr"):
                self.opt = torch.optim.Adam(self.policy.parameters(), lr=self.cfg["lr"])
                self.opt.load_state_dict(payload["optimizer"])
            self.step = payload["optimizer_step"]
            self.history = list(payload.get("history", []))
            self.episodes = sum(int(e.get("episodes", 0)) for e in self.history)
            if self.history:
                self.illegal_action_count = self.history[-1].get("illegal_action_count", 0)
            self.best_eval_winrate = max((-1.0, *(e.get("eval_winrate", -1.0) for e in self.history if "eval_winrate" in e)))
        else:
            self.policy = initial_policy(self.seed, hidden=int(self.cfg.get("hidden", 256)))
            self.policy = self.policy.to(self.device)
            self.opt = torch.optim.Adam(self.policy.parameters(), lr=self.cfg["lr"])
        # Random draws (shuffle, sampling) come from a private generator, not the global seed.
        self.shuffle_seeds = torch.Generator().manual_seed(self.seed + 17)
        if checkpoint and self.history:
            # A resumed shuffle sequence must differ from the already-consumed prefix.
            self.shuffle_seeds.manual_seed(self.seed + 17 + self.step)
        self.collector = Collector(self.cfg, device=str(self.device), emit=self.emit, should_stop=self.should_stop,
                                   should_pause=self.should_pause, client=self.client, opponent_factory=opponent_factory,
                                   seed=self.seed + self.step * 1009)
        self._last_teacher_step = self.step
        if self.should_stop():
            self.close()
            return
        self._init_msg = (f"PPO | step={self.step} episodes={self.episodes} device={self.device} "
                          f"seed={self.seed} deck={self.cfg['right_deck']} opponent={self.cfg.get('opponent', 'random')}")
        self.emit("log", message=self._init_msg)

    def _ppo_update(self, batch: RolloutBatch, rng: torch.Generator) -> dict:
        self.policy.train()
        n = len(batch.actions)
        obs = torch.as_tensor(batch.obs, dtype=torch.float32, device=self.device)
        masks = torch.as_tensor(batch.masks, dtype=torch.bool, device=self.device)
        acts = torch.as_tensor(batch.actions, dtype=torch.int64, device=self.device)
        old_logp = torch.as_tensor(batch.log_probs, dtype=torch.float64, device=self.device)
        adv = torch.as_tensor(batch.advantages, dtype=torch.float64, device=self.device)
        ret = torch.as_tensor(batch.returns, dtype=torch.float64, device=self.device)
        # Never let illegal heads leak into normalization; every sampled action was checked legal.
        if not masks.gather(1, acts.unsqueeze(1)).all():
            raise ValueError("PPO received an illegal sampled action")
        # Scale advantage using terminal return variance-aware standard deviation, controlled in config.
        if self.cfg.get("normalize_advantage", True):
            std = adv.std(unbiased=False)
            if std > 1e-8:
                adv = (adv - adv.mean()) / (std + 1e-8)
        batch_size = self.cfg["minibatch_size"]
        completed_epochs = 0
        approx_kl = clip_frac = entropy = 0.0
        for _ in range(self.cfg["epochs"]):
            permutation = torch.randperm(n, generator=rng).to(self.device)
            aborted = False
            for start in range(0, n, batch_size):
                index = permutation[start:start + batch_size]
                logits, values = self.policy(obs[index], masks[index])
                logp_full = F.log_softmax(logits.double(), dim=-1)
                legal = masks[index]
                logp = logp_full.gather(-1, acts[index].unsqueeze(1)).squeeze(1)
                # Masked log_probs are -inf; compute entropy from normalized legal log probabilities only.
                masked_log = torch.log_softmax(logits.double().masked_fill(~legal, -1e5), dim=-1)
                log_normalizer = torch.logsumexp(masked_log.masked_fill(~legal, float("-inf")), dim=-1)
                log_prob_all = logp_full - log_normalizer.unsqueeze(-1)
                ent = -(log_prob_all[legal].exp() * log_prob_all[legal]).sum()
                ratio = (logp - old_logp[index]).exp()
                advantage = adv[index]
                pg = -torch.min(ratio * advantage, ratio.clamp(1 - self.cfg["clip_eps"], 1 + self.cfg["clip_eps"]) * advantage).mean()
                vf = (values.double() - ret[index]).pow(2).mean()
                # Add entropy only on present legal logits, not on masked -inf entries.
                loss = pg + self.cfg["value_coef"] * vf - self.cfg["entropy_coef"] * ent
                if not torch.isfinite(loss):
                    raise RuntimeError("non-finite PPO loss")
                self.opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(self.policy.parameters(), max_norm=self.cfg["max_grad_norm"])
                self.opt.step()
                approx_kl = float((old_logp[index] - logp).mean().item())
                clip_frac = float(((ratio - 1).abs() > self.cfg["clip_eps"]).float().mean().item())
                entropy = float(ent.item() / len(index))
                if self.cfg.get("target_kl") is not None and approx_kl > 1.5 * self.cfg["target_kl"]:
                    aborted = True
                    break
            if not aborted:
                completed_epochs += 1
                break
        self.policy.eval()
        return {"approx_kl": approx_kl, "clip_frac": clip_frac, "entropy": entropy, "epochs_completed": completed_epochs}

    def _immutable_cfg(self) -> dict:
        # JSON round-trip lets PyTorch's weights_only checkpoint loader consume the config.
        import json
        return json.loads(json.dumps(self.cfg))

    def save_checkpoint(self, path: str | Path) -> str:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp")
        torch.save(checkpoint_payload(self.policy, self.opt, self.step, self._immutable_cfg(),
                                      history=self.history[-int(self.cfg.get("checkpoint_history", 50)):]), tmp)
        tmp.replace(dest)
        return str(dest)

    def train(self, *, updates: int | None = None, eval_every: int | None = None, eval_games: int | None = None):
        max_updates = int(updates if updates is not None else self.cfg.get("updates", 20))
        every = int(eval_every if eval_every is not None else self.cfg.get("eval_every", 5))
        games = int(eval_games if eval_games is not None else self.cfg.get("eval_games", 20))
        if max_updates < 1 or every < 0 or games < 0:
            raise ValueError("updates must be positive; eval intervals/games must be nonnegative")
        ckpt_path = self.output_dir / "latest.pt"
        try:
            for _ in range(max_updates):
                if self.should_stop():
                    break
                while self.should_pause() and not self.should_stop():
                    time.sleep(0.05)
                if self.should_stop():
                    break
                try:
                    rollout = self.collector.collect(self.policy)
                except RuntimeError:
                    if self.should_stop():
                        self.save_checkpoint(ckpt_path)
                        return str(ckpt_path)
                    raise
                if self.collector.transitions_dropped:
                    self.emit("log", message=f"excluded {self.collector.transitions_dropped} incomplete transitions from PPO")
                    self.collector.transitions_dropped = 0
                metrics = self._ppo_update(rollout, self.shuffle_seeds)
                self.step += self.collector.rollouts * self.cfg["rollout_steps"] * self.cfg["workers"]
                self.collector.accept_update(self.step, self.policy)
                self.episodes += rollout.episodes
                self.illegal_action_count = self.collector.illegal_action_count
                record = {"update": self.step, "optimizer_step": self.step, "episodes": rollout.episodes,
                          "total_episodes": self.episodes, "illegal_action_count": self.illegal_action_count,
                          "train_reward_mean": float(np.mean(rollout.rewards)),
                          "win_rate": float(np.mean([e["win"] for e in rollout.episode_stats])) if rollout.episodes else None,
                          "avg_steps": float(np.mean([e["units"] for e in rollout.episode_stats])) if rollout.episodes else None,
                          "fresh_action_fraction": rollout.fresh_fraction,
                          "replayed_tail_steps": rollout.replayed_steps,
                          "train_episodes_this_update": rollout.episodes,
                          "truncated": rollout.truncated}
                record.update(metrics)
                if every > 0 and games > 0 and self.step // self.cfg["rollout_steps"] % every == 0 and not self.should_stop():
                    ev = self.evaluate(games=games, opponents=self.cfg.get("eval_opponents", ["random", "rule"]))
                    record.update({f"eval_{k}": v for k, v in ev.items() if k not in {"per_opponent", "games_records"}})
                    record["eval_by_opponent"] = ev["per_opponent"]
                    if ev["illegal_action_count"] != 0:
                        self.illegal_action_count += ev["illegal_action_count"]
                    self.emit("eval", step=self.step, **ev)
                    if ev["winrate"] > self.best_eval_winrate and self.cfg.get("save_best", True):
                        self.best_eval_winrate = ev["winrate"]
                        self.save_checkpoint(self.output_dir / "best.pt")
                if self.cfg.get("opponent") in {"pool", "hybrid_pool"}:
                    sp = self.cfg.get("selfplay", {})
                    interval = int(sp.get("interval", 5))
                    if interval < 1:
                        raise ValueError("selfplay.interval must be positive")
                    if self.step // self.cfg["rollout_steps"] - self._last_teacher_step // self.cfg["rollout_steps"] >= interval:
                        uid = self.collector.pool.freeze(self.policy, self.step, max_size=int(sp.get("pool_size", 4)),
                                                         persist_dir=self.output_dir if sp.get("persist", True) else None)
                        self._last_teacher_step = self.step
                        record["frozen_opponent"] = uid
                        self.emit("log", message=f"frozen opponent {uid} pool={len(self.collector.pool.entries)}")
                self.history.append(record)
                self.save_checkpoint(ckpt_path)
                self.emit("metrics", **record)
                self.emit("log", message=f"step {self.step} | episodes {self.episodes} | kl={metrics['approx_kl']:.4f} ent={metrics['entropy']:.4f} | illegal={self.illegal_action_count}")
            if not self.should_stop():
                self.save_checkpoint(self.output_dir / "final.pt")
            return str(self.output_dir / ("final.pt" if not self.should_stop() else "latest.pt"))
        except KeyboardInterrupt:
            self.save_checkpoint(ckpt_path)
            return str(ckpt_path)
        finally:
            self.close()

    def evaluate(self, *, games: int = 20, opponents=None, swap_sides: bool = False):
        from kards_train.eval.evaluator import evaluate_policy
        return evaluate_policy(self.policy, self.client, self.cfg, path=self.output_dir / "latest.pt",
                               games=games, opponents=opponents, swap_sides=swap_sides,
                               seed=self.seed + self.step + int(self.cfg.get("eval_seed_offset", 500000)),
                               should_stop=self.should_stop, epoch_paths=self._epoch_paths())

    def _epoch_paths(self):
        if self.cfg.get("opponent") not in {"pool", "hybrid_pool"}:
            return None
        return {e["id"].split("-")[1]: e["checkpoint"] for e in self.collector.pool.entries
                if "checkpoint" in e and e["id"].startswith("epoch-")}

    def close(self):
        self.collector.close()
