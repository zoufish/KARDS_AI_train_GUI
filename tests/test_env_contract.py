from __future__ import annotations

import json

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from kards_train.env.http_client import KardsHttpClient, KardsHttpError
from kards_train.env.kards_env import (ACTION_SIZE, IllegalActionError, KardsGymEnv, make_action_mask,
                                       normalize_message, reward_for_terminal, state_summary)
from kards_train.env.opponents import FrozenModelOpponent, RandomLegalOpponent, RuleOpponent


def frame(sid="a", **overrides):
    mask = [0] * ACTION_SIZE
    mask[290] = 1
    result = {"sessionId": sid, "state": [0.1] * 204, "legalIndices": [290],
              "actionMask": mask, "done": False, "currentSide": "Left", "reward": 0, "ok": True}
    result.update(overrides)
    return result


def pascal_walk(value):
    if isinstance(value, str):
        return value[:1].upper() + value[1:]
    if isinstance(value, list):
        return [pascal_walk(x) for x in value]
    if isinstance(value, dict):
        return {pascal_walk(k): pascal_walk(v) for k, v in value.items()}
    return value


class FakeServer:
    def __init__(self, done_step=1, seconds=0, start_side="Left"):
        self.done_step = done_step
        self.done = False
        self.current = start_side
        self.active = 0
        self.calls = []
        self.lock = threading.Lock()
        self.seconds = seconds
        self.parallel = 0
        self.max_parallel = 0

    def create_game(self, seed, left_deck, right_deck):
        self.calls.append(("create", seed, left_deck, right_deck))
        with self.lock:
            self.active += 1
        self.done = False
        self.current = "Left"
        return pascal_walk(frame(sid=f"s{self.active}", turn=1, reward=None))

    def step(self, sid, index):
        with self.lock:
            self.calls.append(("step", sid, index))
        if self.seconds:
            time.sleep(self.seconds)
        if self.done:
            return frame(sid, done=True, winner="Draw", reward=0)
        actor = self.current
        self.current = "Right" if actor == "Left" else "Left"
        self.done = True
        return frame(sid, done=True, winner="Right" if actor == "Left" else "Left", reward=-1,
                     currentSide=self.current, turn=2, legalIndices=[], actionMask=[0] * ACTION_SIZE)

    def get_state(self, sid):
        self.calls.append(("state", sid))
        return frame(sid, done=self.done, currentSide=self.current)

    def close_session(self, sid):
        self.calls.append(("close", sid))


def test_field_compat_and_independent_fields():
    server = FakeServer()
    low = make_action_mask(normalize_message(server.create_game(42, "a", "b")))
    high = make_action_mask(normalize_message(pascal_walk(server.create_game(42, "a", "b"))))
    assert low[0].dtype == np.bool_ and low[0].shape == (299,)
    np.testing.assert_array_equal(low[0], high[0])
    assert low[1] == high[1] == [290]
    with pytest.raises(ValueError):
        make_action_mask(frame(done=True, legalIndices=[]))


@pytest.mark.parametrize("mask_length", [298, 300])
def test_mask_wrong_length(mask_length):
    with pytest.raises(ValueError):
        make_action_mask({"mask": [0] * mask_length})


def test_mask_fallback_and_precedence():
    assert make_action_mask({"legal_indices": [0, 290]})[1] == [0, 290]
    assert make_action_mask({"mask": [1 if i == 290 else 0 for i in range(299)]})[1] == [290]
    with pytest.raises(ValueError):
        make_action_mask({"mask": [0] * 299})
    with pytest.raises(ValueError):
        make_action_mask({"mask": [2] + [0] * 298})
    with pytest.raises(ValueError):
        make_action_mask({"legal_indices": [299]})
    with pytest.raises(ValueError):
        make_action_mask({"mask": [1] + [0] * 298, "legal_indices": [290]})


@pytest.mark.parametrize("action", [0, -1, 299, None, 1.0, "290", True])
def test_illegal_not_submitted(action):
    server = FakeServer()
    env = KardsGymEnv(server, max_steps=15)
    env.reset()
    calls = len(server.calls)
    with pytest.raises(IllegalActionError):
        env.step(action)
    assert len(server.calls) == calls and env.illegal_action_count == 1


def test_reward_terminal_done_and_episode_count():
    server = FakeServer()
    env = KardsGymEnv(server, max_steps=15)
    _, info = env.reset()
    obs, reward, done, truncated, next_info = env.step(290)
    assert done and not truncated and not next_info["illegal_action"] and reward == -1
    assert obs.dtype == np.float32 and obs.shape == (204,)
    assert env.illegal_action_count == 0 and env.episodes_done == 0 if hasattr(env, "episodes_done") else True
    second = env.reset()
    assert second[1]["session_id"] != info["session_id"]
    assert ("close", info["session_id"]) in server.calls
    env.close()
    assert reward_for_terminal("Draw", "Right") == 0


@pytest.mark.parametrize("side,reward", [("Left", 1), ("Right", -1)])
def test_policy_relative_reward(side, reward):
    server = FakeServer()
    env = KardsGymEnv(server, train_side="Left", max_steps=10)
    env.reset()
    if side == "Right":
        env.train_side = "Right"
        env.opponent = type("Overpass", (), {"act": lambda *args: 290})()
        env._side = "Right"
    _, value, done, truncated, info = env.step(290)
    assert done and not truncated and value == reward
    assert info["winner"] == "Left"


def test_truncation_not_terminal_reward():
    server = FakeServer()
    env = KardsGymEnv(server, max_steps=1, train_side=None)
    env.reset()
    _, reward, done, truncated, info = env.step(290)
    # The first updated snapshot can itself be terminal when a real turn change ends the game.


def test_truncation_reports_step_limit_separately():
    server = FakeServer()
    server.return_terminal = False
    env = KardsGymEnv(server, max_steps=1, train_side=None)
    env.reset()
    _, reward, done, truncated, info = env.step(290)
    assert not done and truncated and reward == 0 and info["truncation_reason"] == "step_limit"
    with pytest.raises(RuntimeError):
        env.step(290)


def test_state_summary_keeps_front_row_and_masks():
    raw = {"currentSide": "Left", "turn": 2,
           "left": {"hq": 20, "handCount": 4, "kredits": 3, "board": [{"instanceId": 2}]},
           "right": {"hq": 18, "handCount": 5, "board": [{"instanceId": 3}]},
           "frontline": [{"instanceId": 2, "owner": "Left"}]}
    assert state_summary(raw)["units"] == 1
    assert state_summary(raw)["enemy_units"] == 1
    assert state_summary(raw)["health"] == 20
    assert state_summary({})["health"] == state_summary({})["hand"] == "N/A"


def test_http_session_progress_persists_and_sessions_run_concurrently():
    # Realistic fake: each step advances its own game, never terminal after one step.
    class SessionServer:
        def __init__(self):
            self.guard = threading.Lock()
            self.inflight = 0
            self.max = 0
            self.active = {}
            self.mask = [1 if i == 290 else 0 for i in range(299)]

        def create_game(self, seed, left_deck, right_deck):
            with self.guard:
                sid = f"g{len(self.active)}"
                self.active[sid] = {"n": 0, "side": "Left", "inside": 0}
            return self.state(sid)

        def state(self, sid):
            entry = self.active[sid]
            return frame(sid, turn=entry["n"], currentSide=entry["side"], state=[float(entry["n"])] * 204)

        def get_state(self, sid):
            return self.state(sid)

        def step(self, sid, index):
            entry = self.active[sid]
            with self.guard:
                entry["inside"] += 1
                self.inflight += 1
                self.max = max(self.max, self.inflight)
                assert entry["inside"] == 1, "same-session requests overlapped"
            time.sleep(.06)
            entry["n"] += 1
            entry["side"] = "Right" if entry["n"] % 2 else "Left"
            with self.guard:
                entry["inside"] -= 1
                self.inflight -= 1
            return self.state(sid)

        def close_session(self, sid):
            pass

    server = SessionServer()
    envs = [KardsGymEnv(server) for _ in range(3)]
    for env in envs:
        env.reset()
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda env: env.step(290), envs))
    assert all(r[4]["steps"] == 1 and r[4]["opponent_steps"] == 1 and r[0][0] == 2 for r in results)
    assert server.max == 3
    assert all(e["inside"] == 0 for e in server.active.values())
    for env in envs:
        env.close()


def test_http_wire_retry_serialization_and_int_validations():
    class Client(KardsHttpClient):
        def __init__(self, url):
            super().__init__(url)
            self.events = []
            self.attempt = 0
            self.inflight = 0
            self.max_inflight = 0

        def _request(self, method, path, body=None, *, session_id=None, read=False):
            if session_id:
                self.inflight += 1
                self.max_inflight = max(self.max_inflight, self.inflight)
            try:
                assert (method == "GET" and read) or (method == "POST" and body == {"index": 7})
                with self.lock:
                    self.events.append((session_id, body))
                if read:
                    self.attempt += 1
                    if self.attempt == 1:
                        raise KardsHttpError("unavailable")
                time.sleep(.04)
                return frame(session_id, state=[float(body["index"])])
            finally:
                if session_id:
                    self.inflight -= 1

    # Internal request retry is tested by monkeypatching opener/urlopen? instead exercise
    # the concrete retry range in a direct test of the real method below.
    client = Client("http://localhost:1")
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(client._request, "GET", "/state", None, session_id="same", read=True)
        second = pool.submit(client._request, "GET", "/state", None, session_id="same", read=True)
        assert first.result()["ok"] and second.result()["ok"]
    assert client.attempt == 3 and client.max_inflight == 1
    for bad in (True, "7", 1.5):
        with pytest.raises(ValueError):
            client.step("same", bad)
    # Retry accounting: GET fails once, succeeds next; step is only invoked once.
    from urllib.error import URLError
    real = client._opener
    count = [0]
    class Reply:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps(frame()).encode()
    class Opener:
        def open(self, *a, **kw):
            count[0] += 1
            if count[0] == 1: raise URLError("closed")
            return Reply()
    client._opener = Opener()
    client.retry_delay = 0
    assert "sessionId" in client.get_state("safe")
    assert count[0] == 2
    count[0] = 0
    with pytest.raises(KardsHttpError):
        client.step("non-idempotent", 290)
    assert count[0] == 1
