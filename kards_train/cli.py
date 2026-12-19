"""Single entry point: python -m kards_train --mode ..."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .paths import CONFIG_ROOT, RUNS_ROOT


def _json(value, **kw):
    options = {"ensure_ascii": False, "allow_nan": False}
    options.update(kw)
    return json.dumps(value, **options)


def _write_json(path: Path, object: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_json(object, indent=2), encoding="utf-8")
    tmp.replace(path)


def default_config() -> dict:
    from .train.ppo import load_config
    return load_config(CONFIG_ROOT / "base.yaml")


def parse_overrides(pairs: list[str]) -> dict:
    cfg: dict = {}
    for item in pairs:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"expected key=value, got {item!r}")
        value = yaml_load(raw)
        if "." in key and "." not in raw:   # e.g. --set opponent=rule isn't dotted anyway
            pass
        section, dot, subkey = key.partition(".")
        if dot:
            cfg.setdefault(section, {})[subkey] = value
        else:
            cfg[section] = value
    return cfg


def yaml_load(raw: str):
    import yaml
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid override value {raw!r}") from exc


def _mode_decks(args) -> int:
    from .env.http_client import KardsHttpClient
    rows = KardsHttpClient(args.url, read_retries=args.retries).get_decks()
    from kards_train.env.kards_env import _field
    items = [_field(i, "deck", "preset", "value") if isinstance(_field(i, "deck", "preset", "value"), dict) else i
             for i in rows.get("items", rows.get("decks", []))]
    complete = [item for item in items if _field(item, "complete", default=False) and _field(item, "legal", default=False)]
    print(f"Simulator reported {len(complete)} / {len(items)} complete; this is a rule/catalog audit, not a gameplay validation.")
    for item in items:
        name = str(_field(item, "name", default=""))
        key = str(_field(item, "key", "index", default="?"))
        status = "OK" if item in complete else "MISSING/INVALID"
        missing, warnings = _field(item, "missing", default=[]), _field(item, "warnings", default=[])
        total = _field(item, "total", default=0)
        print(f"{key:24} {name:16} {str(total):>2} cards  {status}  missing={len(missing or [])} notes={len(warnings or [])}")
    return 0


def _mode_smoke(args) -> int:
    from .env.http_client import KardsHttpClient
    from .env.kards_env import KardsGymEnv
    from .env.opponents import RandomLegalOpponent, RuleOpponent
    from .eval.evaluator import wilson_interval
    cfg = default_config()
    results, episodes = [], []
    t0 = time.perf_counter()
    with KardsHttpClient(args.url, timeout=args.timeout, read_retries=args.retries) as client:
        opponent_kinds = args.opponents
        results = []
        for oi, kind in enumerate(opponent_kinds):
            for i in range(args.games):
                seed = args.seed + i + oi * 10000
                opp = RandomLegalOpponent(seed) if kind == "random" else RuleOpponent(seed)
                env = KardsGymEnv(client, left_deck=args.left_deck, right_deck=args.right_deck,
                                  opponent=opp, seed=seed, max_steps=args.max_steps, max_opponent_steps=args.max_opponent_steps)
                try:
                    _, info = env.reset()
                    rng = __import__("numpy").random.default_rng(seed + 31)
                    while True:
                        action = int(rng.choice(info["legal_indices"]))
                        if args.agent == "rule":
                            action = RuleOpponent(seed).act(env.obs, info["action_mask"], info["raw_state"])
                        elif args.agent == "epoch":
                            action = int(info["legal_indices"][-1])
                        _, reward, done, truncated, info = env.step(action)
                        if done or truncated:
                            break
                    row = {"opponent": kind, "success": bool(done and not truncated), "reward": reward,
                           "winner": info.get("winner"), "steps": info["steps"] + info["opponent_steps"],
                           "illegal": env.illegal_action_count, "server_illegal": info["raw_state"].get("stats", {}).get("illegal", 0),
                           "session": info["session_id"], "truncated": truncated, "seed": seed,
                           "truncation_reason": info.get("truncation_reason")}
                    results.append(row)
                finally:
                    env.close()
    successful = [r for r in results if r["success"]]
    n = len(successful)
    output = {"games_requested": len(results), "games_completed": n, "wins": sum(r["reward"] > 0 for r in successful),
              "draws": sum(r["reward"] == 0 for r in successful), "losses": sum(r["reward"] < 0 for r in successful),
              "winrate": sum(r["reward"] > 0 for r in successful) / n if n else None,
              "winrate_ci95": wilson_interval(sum(r["reward"] > 0 for r in successful), n), "truncated": sum(r["truncated"] for r in results),
              "illegal_action_count": sum(r["illegal"] for r in results), "server_illegal": sum(r["server_illegal"] for r in results),
              "avg_steps": sum(r["steps"] for r in successful) / n if n else None, "wall_seconds": time.perf_counter() - t0,
              "seed": args.seed, "left_deck": args.left_deck, "right_deck": args.right_deck, "agent": args.agent,
              "opponents": opponent_kinds, "max_steps": args.max_steps, "max_opponent_steps": args.max_opponent_steps,
              "records": results}
    if args.out:
        _write_json(Path(args.out), output)
    summary = {k: v for k, v in output.items() if k != "records"}
    print(_json(summary, indent=2))
    return 0 if n == len(results) and output["illegal_action_count"] == output["server_illegal"] == 0 else 1


def _mode_train(args, cfg: dict | None = None) -> int:
    from .train.ppo import PPOTrainer, load_config
    cfg = dict(cfg or load_config(args.config))
    if args.server_url:
        cfg["server_url"] = args.server_url
    for key in ("updates", "eval_every", "eval_games", "rollout_steps", "workers"):
        value = getattr(args, key, None)
        if value is not None:
            cfg[key] = value
    if args.seed is not None:
        cfg["seed"] = args.seed
    dest = Path(args.out or RUNS_ROOT / f"ppo-{time.strftime('%Y%m%d-%H%M%S')}")
    dest.mkdir(parents=True, exist_ok=True)
    # --resume may also be supplied directly by the GUI. Auto-load latest for an existing run.
    resume = args.resume or (str(dest / "latest.pt") if (dest / "latest.pt").is_file() else None)
    if resume and not Path(resume).is_file():
        raise FileNotFoundError(resume)
    _write_json(dest / "config.json", cfg)
    metrics_file = dest / "metrics.jsonl"
    with metrics_file.open("a", encoding="utf-8") as mf:
        logs = (dest / "train.log").open("a", encoding="utf-8", buffering=1)
        def emit(event, **payload):
            if event == "log":
                line = payload.get("message", "")
                print(line, flush=True)
                logs.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
            elif event == "metrics":
                row = {"wall_time": time.time(), **payload}
                mf.write(_json(row) + "\n")
                mf.flush()
                print(_json({k: v for k, v in payload.items() if k in
                             ("optimizer_step", "total_episodes", "approx_kl", "entropy",
                              "train_reward_mean", "truncated", "illegal_action_count", "eval_winrate")}), flush=True)
        trainer = PPOTrainer(cfg, dest, emit=emit, checkpoint=resume, device=args.device)
        try:
            final = trainer.train(updates=args.updates, eval_every=args.eval_every, eval_games=args.eval_games)
        finally:
            logs.close()
    print(f"CHECKPOINT {final}")
    return 0


def _mode_eval(args) -> int:
    from .train.ppo import load_config
    from .agents.mlp_policy import load_policy
    from .env.http_client import KardsHttpClient
    from .eval.evaluator import evaluate_policy
    cfg = load_config(args.config)
    if args.server_url:
        cfg["server_url"] = args.server_url
    model = load_policy(args.model, device=args.device)
    # External frozen-policy opponents always use a separate CPU copy, independent of train_side.
    cfg["train_side"] = None
    with KardsHttpClient(cfg["server_url"], read_retries=args.retries) as client:
        results = evaluate_policy(model, client, cfg, path=args.model, games=args.games,
                                  opponents=args.opponents, swap_sides=args.swap_sides, seed=args.seed,
                                  epoch_paths=args.epoch)
    if args.out:
        _write_json(Path(args.out), results)
    print(_json({k: v for k, v in results.items() if k != "games_records"}, ensure_ascii=False, indent=2))
    return 0 if results["illegal_action_count"] == 0 and results["truncated"] == 0 else 2


def _mode_eval_random(args) -> int:
    from .train.ppo import load_config
    from .agents.mlp_policy import MLPPolicy
    from .env.http_client import KardsHttpClient
    from .eval.evaluator import evaluate_policy
    cfg = load_config(CONFIG_ROOT / "base.yaml")
    cfg["server_url"] = args.server_url or cfg["server_url"]
    from .agents.mlp_policy import initial_policy
    policy = initial_policy(args.seed)
    with KardsHttpClient(cfg["server_url"], read_retries=args.retries) as client:
        results = evaluate_policy(policy, client, cfg, games=args.games, opponents=args.opponents,
                                  swap_sides=args.swap_sides, seed=args.seed)
    if args.out:
        _write_json(Path(args.out), results)
    print(_json({k: v for k, v in results.items() if k != "games_records"}, ensure_ascii=False, indent=2))
    return 0 if results["illegal_action_count"] == 0 and results["truncated"] == 0 else 2


def _mode_gui(args) -> int:
    from .gui.dashboard import main
    return main(config=args.config, url=args.server_url, checkpoint=args.model, export=args.export)


def _mode_probe(args) -> int:
    from .env.http_client import KardsHttpClient
    from .env.kards_env import KardsGymEnv
    with KardsHttpClient(args.url, read_retries=args.retries) as client:
        env = KardsGymEnv(client, left_deck=args.left_deck, right_deck=args.right_deck, seed=args.seed)
        try:
            obs, info = env.reset()
            keys = sorted(info["raw_state"])
            print(_json({"obs_shape": list(obs.shape), "obs_dtype": str(obs.dtype), "actor": info["acting_side"],
                         "turn": info["raw_state"].get("turn"), "legal_indices": info["legal_indices"],
                         "summary": __import__("kards_train.env.kards_env", fromlist=["state_summary"]).state_summary(info["raw_state"], side=info["acting_side"], head=info["raw_state"]),
                         "first_legal_action": (info["raw_state"].get("legalActions") or [None])[0],
                         "state_keys": keys, "state_size": len(obs), "action_size": len(info["action_mask"])}, indent=2))
        finally:
            env.close()
    return 0


def _parser():
    p = argparse.ArgumentParser(prog="python -m kards_train", description="KARDS Gym / PPO training / offline evaluation")
    modes = p.add_subparsers(dest="mode", required=True)
    decks = modes.add_parser("decks", help="audit simulator deck presets")
    decks.add_argument("--url", default="http://127.0.0.1:8642")
    decks.add_argument("--retries", type=int, default=2)
    decks.set_defaults(func=_mode_decks)
    smoke = modes.add_parser("smoke", help="random/rule/simple agent closed-loop on real sessions")
    smoke.add_argument("--url", default="http://127.0.0.1:8642")
    smoke.add_argument("--games", type=int, default=100)
    smoke.add_argument("--opponents", nargs="+", default=["random"])
    smoke.add_argument("--agent", choices=["random", "rule", "epoch"], default="random")
    smoke.add_argument("--left-deck", default="Jp-Pol-Boom")
    smoke.add_argument("--right-deck", default="Jp-USA")
    smoke.add_argument("--seed", type=int, default=42)
    smoke.add_argument("--max-steps", type=int, default=600)
    smoke.add_argument("--max-opponent-steps", type=int, default=200)
    smoke.add_argument("--retries", type=int, default=2)
    smoke.add_argument("--timeout", type=float, default=15)
    smoke.add_argument("--out", type=Path)
    smoke.set_defaults(func=_mode_smoke)
    train = modes.add_parser("train", help="masked MLP PPO training")
    train.add_argument("--config", default=str(CONFIG_ROOT / "base.yaml"))
    train.add_argument("--resume", help="frozen format checkpoint; resumes optimizer count and weights")
    train.add_argument("--out", "--output-dir", dest="out")
    train.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    train.add_argument("--updates", type=int, help="override number of PPO updates")
    train.add_argument("--eval-every", type=int)
    train.add_argument("--eval-games", type=int)
    train.add_argument("--rollout-steps", type=int)
    train.add_argument("--workers", type=int)
    train.add_argument("--seed", type=int)
    train.add_argument("--server-url")
    train.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda"])
    train.set_defaults(func=_mode_train)
    evaluate = modes.add_parser("eval", help="evaluate frozen MLP weights against random/rule/initial/checkpoint")
    evaluate.add_argument("--config", default=str(CONFIG_ROOT / "base.yaml"))
    evaluate.add_argument("--model", required=True)
    evaluate.add_argument("--games", type=int, default=20)
    evaluate.add_argument("--opponents", nargs="+", default=["random", "rule"])
    evaluate.add_argument("--swap-sides", action="store_true")
    evaluate.add_argument("--seed", type=int, default=500000)
    evaluate.add_argument("--epoch", action="append", default=[], type=int, help="frozen training epoch IDs for selfplay opponent")
    evaluate.add_argument("--server-url")
    evaluate.add_argument("--device", default="cpu", choices=["cpu", "cuda"])
    evaluate.add_argument("--retries", type=int, default=2)
    evaluate.add_argument("--out", type=Path)
    evaluate.set_defaults(func=_mode_eval)
    rand = modes.add_parser("eval-random", help="untrained masked MLP baseline with confidence interval")
    rand.add_argument("--games", type=int, default=50)
    rand.add_argument("--opponents", nargs="+", default=["random"])
    rand.add_argument("--swap-sides", action="store_true")
    rand.add_argument("--seed", type=int, default=42)
    rand.add_argument("--server-url")
    rand.add_argument("--retries", type=int, default=2)
    rand.add_argument("--out", type=Path)
    rand.set_defaults(func=_mode_eval_random)
    gui = modes.add_parser("gui", help="training monitor and controller")
    gui.add_argument("--config", default=str(CONFIG_ROOT / "base.yaml"))
    gui.add_argument("--server-url")
    gui.add_argument("--model", "--resume", dest="model", help="resume this trained MLP on the running simulator")
    gui.add_argument("--export", metavar="EVENTS.json", help="render recorded monitoring events to PNG without running training")
    gui.set_defaults(func=_mode_gui)
    probe = modes.add_parser("probe", help="inspect a live session response (read-only observation; closes it after use)")
    probe.add_argument("--url", default="http://127.0.0.1:8642")
    probe.add_argument("--left-deck", default="Jp-Pol-Boom")
    probe.add_argument("--right-deck", default="Jp-USA")
    probe.add_argument("--seed", type=int, default=42)
    probe.add_argument("--retries", type=int, default=2)
    probe.set_defaults(func=_mode_probe)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.func == _mode_train:
            # Read once, then apply dotted overrides directly to the config, preserving types.
            from .train.ppo import load_config
            cfg = load_config(args.config)
            for pair in args.set:
                key, sep, value = pair.partition("=")
                if not sep or not key:
                    raise ValueError(f"invalid override: {pair!r}")
                parts = key.split(".")
                target = cfg
                for part in parts[:-1]:
                    target = target.setdefault(part, {})
                target[parts[-1]] = yaml_load(value)
            return args.func(args, cfg)
        if getattr(args, "games", 1) < 1 or getattr(args, "retries", 0) < 0:
            raise ValueError("games must be positive and retries nonnegative")
        return args.func(args)
    except (OSError, ValueError, RuntimeError) as exc:
        import traceback
        if args.mode == "gui":
            traceback.print_exc()
        else:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
