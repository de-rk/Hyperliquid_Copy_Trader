"""Persistent one-copy-per-loss-episode state for target position tracking."""

import json
import math
import os
from pathlib import Path


def target_loss_hits(positions, equity: float | None, pct: float) -> list:
    """Return positions whose own unrealized loss reaches a share of target equity."""
    if equity is None or not math.isfinite(equity) or equity <= 0:
        return []
    if not math.isfinite(pct) or pct <= 0:
        return []
    threshold = equity * pct / 100.0
    return sorted(
        (p for p in positions if abs(p.size) > 0
         and math.isfinite(p.unrealized_pnl) and p.unrealized_pnl <= -threshold),
        key=lambda p: p.unrealized_pnl,
    )


def loss_copy_state_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data" / "target_loss_copy_state.json"


def load_loss_copy_state() -> dict[str, list[str]]:
    path = loss_copy_state_path()
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(
        not isinstance(value, list) or not all(isinstance(key, str) for key in value)
        for value in data.values()
    ):
        raise ValueError("Invalid target loss copy state")
    return data


def save_loss_copy_state(data: dict[str, list[str]]) -> None:
    path = loss_copy_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)
