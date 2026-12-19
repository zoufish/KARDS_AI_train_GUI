"""Workspace-relative data paths; no paths point to the developer's machine."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SIM_ROOT = ROOT / "kards-sim-main"
UI_ROOT = ROOT / "2048" / "2048_remote"
RUNS_ROOT = ROOT / "outputs"
CONFIG_ROOT = Path(__file__).resolve().parent / "configs"
