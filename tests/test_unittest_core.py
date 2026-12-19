"""Standard-library integration tests: no pytest assertion rewriting."""
import sys
import unittest
from pathlib import Path
sys.path.append(str(Path(__file__).resolve().parent))
from test_env_contract import make_action_mask, state_summary, normalize_message
from kards_train.env.http_client import KardsHttpClient


def standard_mask(value):
    from kards_train.env import kards_env
    return kards_env.make_action_mask(value)


def standard_summary(raw, **kw):
    from kards_train.env import kards_env
    return kards_env.state_summary(raw, **kw)


class CoreContracts(unittest.TestCase):
    def test_mask_indices_counts(self):
        from kards_train.env import kards_env
        for indices in ([290], [32, 290], [0, 32, 96, 290]):
            mask, returned = standard_mask({"legal_indices": indices})
            assert len(mask) == 299
            assert returned == indices
            assert int(mask.sum()) == len(indices)
        for length in (298, 300, 1):
            rejected = False
            try:
                standard_mask({"mask": [0] * length})
            except ValueError:
                rejected = True
            assert rejected, length
        rejected = False
        try:
            standard_mask({"mask": [0] * 299})
        except ValueError:
            rejected = True
        assert rejected
        rejected = False
        try:
            standard_mask({"mask": [True] * 299, "legal_indices": [290]})
        except ValueError:
            rejected = True
        assert rejected

    def test_compact_protocol_envelope(self):
        from kards_train.env import kards_env
        nested = {"done": False, "winner": "None", "currentSide": "Right", "turn": 2,
                  "sessionId": "id", "state": [0.05] * 204, "legalIndices": [0, 290]}
        reply = kards_env.normalize_message({"ok": True, "applied": "EndTurn", "reward": 0, "done": False, "obs": nested})
        self.assertFalse(reply["done"])
        self.assertEqual(reply["legal_indices"], [0, 290])
        inferred = standard_mask(reply)
        self.assertEqual(inferred[1], [0, 290])
        self.assertEqual(int(inferred[0].sum()), 2)
        terminal = {**nested, "done": True, "winner": "Left", "legalIndices": []}
        reply = kards_env.normalize_message({"ok": True, "done": True, "reward": 1, "obs": terminal, "applied": "Attack"})
        self.assertTrue(reply["done"])
        self.assertEqual(reply["winner"], "Left")
        self.assertEqual(standard_mask(reply)[1], [])

    def test_state_summary_does_not_double_count_frontline(self):
        from kards_train.env import kards_env
        raw = {"currentSide": "Left", "turn": 3,
               "left": {"hq": 17, "handCount": 4, "board": [{"instanceId": 3}, {"instanceId": 4}]},
               "right": {"hq": 12, "handCount": 3, "board": []},
               "frontline": [{"instanceId": 3, "owner": "Left"}]}
        assert kards_env.state_summary(raw)["units"] == 2
        assert kards_env.state_summary(raw)["health"] == 17
        assert kards_env.state_summary(raw)["hand"] == 4
        assert kards_env.state_summary({})["units"] == "N/A"


if __name__ == "__main__":
    unittest.main()
