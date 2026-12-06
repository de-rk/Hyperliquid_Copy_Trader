"""Per-position take profit: close a winner once it is big enough to matter.

Why a rule and not a trailing stop
----------------------------------
The copy engine mirrors the target, so a position's exit normally comes from
the target closing. This rule is the follower's own floor on greed: when one
position's unrealized profit reaches a fixed share of the wallet's total
equity, the profit is banked instead of being given back when the target
eventually reverses.

Threshold shape
---------------
``threshold = wallet equity * pct / 100``, evaluated against the position's
own unrealized PnL. Expressing it as a share of equity (rather than a percent
of the position or of the entry price) means one number works across a 3x and
a 40x position, and it self-adjusts as the wallet grows: 3% of $1,000 is $30,
3% of $10,000 is $300.

This module is pure decision logic — no exchange, no Telegram, no globals — so
the rule can be tested without a venue.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

# A position that is flat is not a position; ignore float dust.
SIZE_EPSILON = 1e-9


@dataclass(frozen=True)
class TakeProfitHit:
    """One position that has earned enough to be closed."""

    symbol: str
    side: str
    size: float
    unrealized_pnl: float
    threshold_usd: float

    @property
    def multiple(self) -> float:
        """How many times the threshold this position has reached."""
        return self.unrealized_pnl / self.threshold_usd if self.threshold_usd else 0.0


def take_profit_threshold(equity: Optional[float], pct: Optional[float]) -> Optional[float]:
    """Dollar profit that triggers a close, or ``None`` when the rule is off.

    ``pct <= 0`` disables the rule (the switch), and an unknown or non-positive
    equity cannot produce a threshold — closing on a guessed equity would fire
    on every position the moment the API hiccups.
    """
    if pct is None or pct <= 0:
        return None
    if equity is None or equity <= 0:
        return None
    return equity * pct / 100.0


def _row(position: Any) -> Optional[dict[str, Any]]:
    """Normalize a ``Position`` object or a simulated dict to one shape."""
    if isinstance(position, Mapping):
        size = float(position.get("size", 0.0) or 0.0)
        side = str(position.get("side") or ("LONG" if size > 0 else "SHORT")).upper()
        pnl = float(position.get("unrealized_pnl", 0.0) or 0.0)
        symbol = str(position.get("symbol") or "")
    else:
        size = float(getattr(position, "size", 0.0) or 0.0)
        side_obj = getattr(position, "side", None)
        side = str(getattr(side_obj, "value", side_obj) or ("LONG" if size > 0 else "SHORT")).upper()
        pnl = float(getattr(position, "unrealized_pnl", 0.0) or 0.0)
        symbol = str(getattr(position, "symbol", "") or "")
    if not symbol or abs(size) <= SIZE_EPSILON:
        return None
    return {"symbol": symbol, "side": side, "size": abs(size), "unrealized_pnl": pnl}


def select_take_profit(
    positions: Iterable[Any],
    equity: Optional[float],
    pct: Optional[float],
) -> list[TakeProfitHit]:
    """Positions whose unrealized profit has reached ``pct`` of equity.

    Ordered by profit, largest first: if several qualify at once the biggest
    winner is the one whose give-back would hurt most, and closing it frees the
    most margin. A losing position never qualifies — this rule only banks
    gains, it is not a stop loss.
    """
    threshold = take_profit_threshold(equity, pct)
    if threshold is None:
        return []

    hits: list[TakeProfitHit] = []
    for position in positions or []:
        row = _row(position)
        if row is None:
            continue
        if row["unrealized_pnl"] < threshold:
            continue
        hits.append(
            TakeProfitHit(
                symbol=row["symbol"],
                side=row["side"],
                size=row["size"],
                unrealized_pnl=row["unrealized_pnl"],
                threshold_usd=threshold,
            )
        )
    hits.sort(key=lambda hit: hit.unrealized_pnl, reverse=True)
    return hits
