"""Masked actor/critic MLP. TransformerPolicy is an explicit extension seam (M4)."""

from __future__ import annotations

import torch
from torch import nn

from kards_train.env.kards_env import ACTION_SIZE, IllegalActionError, OBS_SIZE


class TransformerPolicy(nn.Module):
    """Optional structured encoder plug-in. The v0.1 baseline does not implement it."""

    def forward(self, obs, mask=None):
        raise NotImplementedError("TransformerPolicy 是 M4 扩展接口，当前不提供实现")


class MLPPolicy(nn.Module):
    def __init__(self, obs_size: int = OBS_SIZE, action_size: int = ACTION_SIZE, hidden: int = 256):
        super().__init__()
        if (obs_size, action_size) != (OBS_SIZE, ACTION_SIZE):
            raise ValueError("KARDS v0.1 checkpoint requires 204 observations and 299 actions")
        self.obs_size, self.action_size = obs_size, action_size
        self.encoder = nn.Sequential(nn.Linear(obs_size, hidden), nn.ReLU(), nn.Linear(hidden, hidden), nn.ReLU())
        self.policy_head = nn.Linear(hidden, action_size)
        self.value_head = nn.Linear(hidden, 1)
        for module in (self.policy_head, self.value_head):
            nn.init.orthogonal_(module.weight, gain=0.01 if module is self.policy_head else 1.0)
            nn.init.zeros_(module.bias)

    def forward(self, obs, mask=None):
        features = self.encoder(obs)
        logits = self.policy_head(features)
        if mask is not None:
            logits = mask_logits(logits, mask)
        return logits, self.value_head(features).squeeze(-1)


def mask_logits(logits: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    if logits.shape != mask.shape or mask.dtype != torch.bool:
        raise ValueError("mask must be a bool tensor with the same shape as logits")
    if torch.any(~mask.any(dim=-1)):
        raise ValueError("cannot normalize logits without a legal action")
    return logits.masked_fill(~mask, float("-inf"))


def validate_mask(mask: torch.Tensor, logits: torch.Tensor) -> torch.Tensor:
    mask = mask.bool()
    if mask.ndim == 1:
        mask = mask.unsqueeze(0)
    return mask_logits(logits, mask)


@torch.no_grad()
def sample_action(policy: nn.Module, obs: torch.Tensor, mask: torch.Tensor, *, deterministic: bool = False):
    logits, value = policy(obs, mask)
    logits = validate_mask(mask, logits)
    distribution = torch.distributions.Categorical(logits=logits.double())
    action = distribution.probs.argmax(dim=-1) if deterministic else distribution.sample()
    if torch.any(~mask.bool().gather(-1, action.unsqueeze(-1)).squeeze(-1)):
        raise IllegalActionError("policy attempted to sample a masked action")
    return action, distribution.log_prob(action), value


def checkpoint_payload(policy: MLPPolicy, optimizer: torch.optim.Optimizer, step: int, config: dict,
                       *, history: list | None = None) -> dict:
    return {"format": "kards-mlp-ppo-v1", "architecture": "mlp", "obs_size": OBS_SIZE,
            "action_size": ACTION_SIZE, "hidden": policy.encoder[0].out_features,
            "model": {k: v.detach().cpu().clone() for k, v in policy.state_dict().items()},
            "optimizer": optimizer.state_dict(), "optimizer_step": step, "config": config, "history": history or []}


def initial_policy(seed: int = 42, hidden: int = 256) -> MLPPolicy:
    """Deterministic untrained baseline; matches PPOTrainer's freshly initialized policy."""
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(seed)
        return MLPPolicy(hidden=hidden)


def load_policy(path, *, device: str = "cpu") -> MLPPolicy:
    checkpoint = torch.load(path, map_location=device, weights_only=True)
    if not isinstance(checkpoint, dict) or checkpoint.get("format") != "kards-mlp-ppo-v1":
        raise ValueError("unsupported checkpoint; expected frozen MLP PPO checkpoint")
    if checkpoint.get("action_size") != ACTION_SIZE or checkpoint.get("obs_size") != OBS_SIZE or type(checkpoint.get("hidden")) is not int:
        raise ValueError("incompatible observation/action/hidden dimensions")
    # v0.1 intentionally supports single-side training only.
    if checkpoint.get("config", {}).get("train_side", "Left") is None:
        raise ValueError("self-play checkpoints are not supported by this evaluator")
    policy = MLPPolicy(hidden=checkpoint["hidden"])
    policy.load_state_dict(checkpoint["model"])
    policy.to(device)
    return policy
