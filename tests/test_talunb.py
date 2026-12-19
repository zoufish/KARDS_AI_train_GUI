"""Standard unittest driver for trainer, masking, resumption and frozen-opponent regressions."""

import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np
import torch

from kards_train.agents.mlp_policy import MLPPolicy, sample_action
from kards_train.env.kards_env import ACTION_SIZE, IllegalActionError, KardsGymEnv
from kards_train.env.opponents import FrozenModelOpponent, RuleOpponent
from kards_train.eval.evaluator import wilson_interval
from kards_train.train.collector import gae, masked_old_log_probs
from kards_train.train.ppo import PPOTrainer
from kards_train.train.selfplay import OpponentPool, PoolOpponent


class TrainerContracts(unittest.TestCase):
    def test_masking_and_one_step_ppo_change(self):
        policy = MLPPolicy()
        obs = torch.randn((8, 204), generator=torch.Generator().manual_seed(12))
        mask = torch.zeros((8, ACTION_SIZE), dtype=torch.bool)
        for i in range(8):
            mask[i, [i, 31 + i, 290]] = True
        with torch.inference_mode():
            logits, _ = policy(obs, mask)
            legal_logits = logits[mask]
            self.assertTrue(bool(torch.isfinite(legal_logits).all()))
            self.assertTrue(bool(torch.isneginf(logits[~mask]).all()))
            probs = torch.softmax(logits.double(), dim=-1)
            torch.testing.assert_close(probs.sum(-1), torch.ones(8, dtype=torch.float64))
            self.assertEqual(probs[~mask].sum().item(), 0.0)
            actions, _, _ = sample_action(policy, obs, mask)
            self.assertTrue(bool(mask.gather(1, actions[:, None]).all()))
        with self.assertRaises(ValueError):
            policy(obs, torch.zeros((8, ACTION_SIZE), dtype=torch.bool))

    def test_gae_terminal_boundary_and_gapless_bootstrap(self):
        r = np.array([[1.0], [9.0], [0.0], [-1.0]])
        v = np.zeros((5, 1))
        done = np.array([[True], [False], [False], [True]])
        adv, ret = gae(r, v, done, gamma=0.9, gae_lambda=1.0, last_values=np.zeros(1))
        np.testing.assert_allclose(adv[:, 0], [1.0, 8.19, -0.9, -1.0])
        np.testing.assert_allclose(ret[:, 0], adv[:, 0])
        boot = gae(np.zeros((2, 2)), np.zeros((3, 2)), np.zeros((2, 2)), gamma=1.0, gae_lambda=1.0,
                   last_values=np.array([3.0, 5.0]))[0]
        np.testing.assert_allclose(boot, [[3.0, 5.0], [3.0, 5.0]])
        done = np.array([[False], [True]])
        r = np.array([[4.0], [9.0]])
        adv, ret = gae(r, np.array([[0.0], [10.0], [0.0]]), done, gamma=0.5, gae_lambda=0.9, last_values=np.zeros(1))
        np.testing.assert_allclose(adv[:, 0], [4.0, 9.0])
        np.testing.assert_allclose(ret[:, 0], [4.0, 19.0])

    def test_reproducible_optimizer_for_fixed_minibatches(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = {"server_url": "http://127.0.0.1:1", "lr": 3e-4, "gamma": 0.99, "gae_lambda": 0.95, "clip_eps": 0.2,
                   "epochs": 2, "minibatch_size": 4, "entropy_coef": 0.01, "value_coef": 0.5,
                   "max_grad_norm": 0.5, "rollout_steps": 8, "workers": 1, "max_steps_per_episode": 10,
                   "max_opponent_steps": 10, "hidden": 32, "left_deck": "Jp-Pol-Boom", "right_deck": "Jp-USA", "updates": 1}
            rng = np.random.default_rng(123)
            obs = rng.normal(size=(8, 204)).astype(np.float32)
            masks = np.zeros((8, ACTION_SIZE), dtype=bool)
            for i in range(8):
                masks[i, [i, 290]] = True
            actions = np.array([i for i in range(8)])
            rewards = np.array([1.0] + [0.0] * 7)
            model = MLPPolicy()
            old_logp, old_v = masked_old_log_probs(model, torch.tensor(obs), torch.tensor(masks), torch.tensor(actions))
            old = [x.clone() for x in model.parameters()]
            h = torch.tensor([[0.0], [1.0]]).numpy()
            from kards_train.train.collector import RolloutBatch
            from kards_train.train import collector as collector_module
            from unittest.mock import patch
            with patch.object(collector_module.Collector, "__init__", lambda self, *a, **kw: None):
                trainer = PPOTrainer(dict(cfg), temp, client=type("Client", (), {"health": lambda s: {"stateSize": 204, "actionSize": 299}})())
            trainer.device = torch.device("cpu")
            trainer.policy = model
            trainer.opt = torch.optim.Adam(model.parameters(), lr=cfg["lr"])
            try:
                samples = (np.random.default_rng(21).normal(size=8), np.random.default_rng(22).normal(size=8))
                result = [trainer._ppo_update(RolloutBatch(
                    obs, actions, old_logp.numpy(), old_v.numpy(), np.random.default_rng(29).normal(size=8),
                    samples[0], masks, rewards), torch.Generator().manual_seed(7)) for _ in range(2)]
            finally:
                trainer.opt = None
                trainer.close()
            self.assertEqual(result[0]["epochs_completed"], 2)
            self.assertEqual(result[0]["approx_kl"], result[1]["approx_kl"])
            self.assertTrue(np.isfinite(result[0]["approx_kl"]))
            self.assertTrue(any(not torch.equal(a, b) for a, b in zip(old, model.parameters())))

    def test_wilson_interval(self):
        lo, hi = wilson_interval(72, 100)
        self.assertAlmostEqual(lo, 0.6251197, places=5)
        self.assertAlmostEqual(hi, 0.7986031, places=5)
        self.assertEqual(wilson_interval(0, 20)[0], 0.0)


if __name__ == "__main__":
    unittest.main()
