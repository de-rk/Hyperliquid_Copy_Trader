"""Checks that a target close fill mirrors as a new position when the follower is flat.

A reduce-only fill used to be skipped whenever the follower did not already
hold the same-side position (for example after the single-position take-profit
closed it). It now mirrors the fill's own direction as an ordinary opening
order: Close Short is a BUY and opens a LONG, Close Long is a SELL and opens a
SHORT. The same rule applies to mirrored resting reduce-only orders. Holding a
matching position still closes with reduce-only; holding the opposite side is
still skipped.

Run:  .venv/bin/python scripts/test_close_as_open.py
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import main  # noqa: E402
from hyperliquid.models import OrderSide, Position, PositionSide  # noqa: E402

PASS = "✅"
FAIL = "❌"
results = []


def check(name: str, cond: bool, detail: str = ""):
    results.append((name, cond, detail))
    print(
        f"{PASS if cond else FAIL} {name}"
        + (f"  -- {detail}" if detail and not cond else "")
    )


class StubExecutor:
    def __init__(self):
        self.market_calls = []
        self.limit_calls = []
        self.last_error = None

    async def get_asset(self, symbol):
        return SimpleNamespace(sz_decimals=2, max_leverage=20)

    async def get_max_leverage(self, symbol):
        return 20

    async def execute_market_order(self, symbol, side, size, leverage=1, reduce_only=False):
        call = {
            "symbol": symbol,
            "side": side,
            "size": float(size),
            "leverage": leverage,
            "reduce_only": reduce_only,
        }
        self.market_calls.append(call)
        return f"mkt-{len(self.market_calls)}"

    async def execute_limit_order(
        self, symbol, side, size, price, leverage=1, reduce_only=False, post_only=False
    ):
        call = {
            "symbol": symbol,
            "side": side,
            "size": float(size),
            "price": float(price),
            "leverage": leverage,
            "reduce_only": reduce_only,
        }
        self.limit_calls.append(call)
        return f"lmt-{len(self.limit_calls)}"


class StubClient:
    def __init__(self, target_balance=100_000.0):
        self.target_balance = target_balance

    async def get_portfolio_account_value(self, address):
        return self.target_balance


def target_position(symbol="xyz:SKHX", side=PositionSide.SHORT, size=100.0, leverage=5.0):
    return Position(
        symbol=symbol,
        side=side,
        size=size,
        entry_price=1000.0,
        current_price=1000.0,
        leverage=leverage,
        unrealized_pnl=0.0,
    )


def reset(positions=None, follower_balance=1000.0):
    main.settings.simulated_trading = True
    main.settings.copy_rules.auto_adjust_size = True
    main.settings.copy_rules.use_limit_orders = False
    main.settings.copy_rules.mirror_pending_orders = True
    main.settings.copy_rules.mirror_order_price = True
    main.settings.copy_rules.max_open_trades = None
    main.settings.sizing.max_position_size = None
    main.settings.sizing.max_total_exposure = None
    main.is_stopped = False
    main.is_paused = False
    main.wallet_unfunded = False
    main.simulated_balance = follower_balance
    main.simulated_positions = {}
    main.simulated_pnl = 0.0
    main.trades_copied_count = 0
    main.processed_fill_ids.clear()
    main.counted_mirror_order_ids.clear()
    main.mirrored_orders.clear()
    main.pending_target_order_ids.clear()
    main.pending_target_fills.clear()
    main.target_fills_seen = 0
    main.last_target_fill_at = None
    main.last_target_fill_desc = ""
    main.last_copy_skip = None
    main.last_copy_success_at = None
    main.notifier = None
    main.executor = StubExecutor()
    main.client = StubClient()
    main.monitor = SimpleNamespace(
        current_state=SimpleNamespace(positions=list(positions or []))
    )


def fill(direction, size=30.0, oid="8001", tid="1", symbol="xyz:SKHX"):
    return {
        "coin": symbol,
        "dir": direction,
        "sz": size,
        "px": 1000.0,
        "oid": oid,
        "tid": tid,
    }


async def test_close_short_without_position_opens_long():
    reset(positions=[target_position(side=PositionSide.SHORT)])
    await main.on_order_fill(fill("Close Short"))
    calls = main.executor.market_calls
    check("平空无仓时发一笔单", len(calls) == 1, str(calls))
    check(
        "按成交方向 BUY 开新仓（非 reduce-only）",
        bool(calls) and calls[0]["side"] == OrderSide.BUY and calls[0]["reduce_only"] is False,
        str(calls[:1]),
    )
    check("数量按资金比例 30 × 1% = 0.3", bool(calls) and abs(calls[0]["size"] - 0.3) < 1e-9, str(calls[:1]))
    pos = main.simulated_positions.get("xyz:SKHX")
    check(
        "模拟账本变成多头新仓",
        bool(pos) and pos.get("side") == "long" and abs(pos.get("size", 0) - 0.3) < 1e-9,
        str(pos),
    )
    check("记为复制成功而非跳过", main.trades_copied_count == 1 and main.last_copy_skip is None,
          f"count={main.trades_copied_count} skip={main.last_copy_skip}")


async def test_close_long_without_position_opens_short():
    reset(positions=[target_position(side=PositionSide.LONG)])
    await main.on_order_fill(fill("Close Long"))
    calls = main.executor.market_calls
    check("平多无仓时发一笔单", len(calls) == 1, str(calls))
    check(
        "按成交方向 SELL 开新仓（非 reduce-only）",
        bool(calls) and calls[0]["side"] == OrderSide.SELL and calls[0]["reduce_only"] is False,
        str(calls[:1]),
    )
    pos = main.simulated_positions.get("xyz:SKHX")
    check(
        "模拟账本变成空头新仓",
        bool(pos) and pos.get("side") == "short" and abs(pos.get("size", 0) + 0.3) < 1e-9,
        str(pos),
    )


async def test_close_short_with_short_position_still_reduce_only():
    # The monitor snapshot is already post-fill: 70 left after closing 30 of 100.
    reset(positions=[target_position(side=PositionSide.SHORT, size=70.0)])
    main.simulated_positions["xyz:SKHX"] = {
        "size": -1.0, "entry_price": 1100.0, "side": "short", "leverage": 5,
    }
    await main.on_order_fill(fill("Close Short"))
    calls = main.executor.market_calls
    check(
        "有同向仓位仍发 reduce-only BUY 平仓",
        len(calls) == 1 and calls[0]["side"] == OrderSide.BUY and calls[0]["reduce_only"] is True,
        str(calls),
    )
    check("按目标减仓比例 30% 平 0.3", bool(calls) and abs(calls[0]["size"] - 0.3) < 1e-9, str(calls[:1]))
    pos = main.simulated_positions.get("xyz:SKHX")
    check(
        "原空头剩 0.7，没有变成多头",
        bool(pos) and abs(pos.get("size", 0) + 0.7) < 1e-9 and pos.get("side") == "short",
        str(pos),
    )


async def test_close_short_with_opposite_position_still_skipped():
    reset(positions=[target_position(side=PositionSide.SHORT)])
    main.simulated_positions["xyz:SKHX"] = {
        "size": 0.5, "entry_price": 1000.0, "side": "long", "leverage": 5,
    }
    await main.on_order_fill(fill("Close Short"))
    check("反向持仓时不发单", not main.executor.market_calls, str(main.executor.market_calls))
    check(
        "仍记录为没有匹配的跟随仓位",
        bool(main.last_copy_skip) and main.last_copy_skip.get("category") == "没有匹配的跟随仓位",
        str(main.last_copy_skip),
    )


async def test_mirror_close_order_without_position_opens_new():
    reset(positions=[target_position(side=PositionSide.SHORT)])
    await main._mirror_new_order({
        "coin": "xyz:SKHX",
        "side": "B",
        "sz": 30.0,
        "limitPx": 1000.0,
        "oid": "7001",
        "dir": "Close Short",
        "reduceOnly": True,
    })
    calls = main.executor.limit_calls
    check("镜像平仓挂单无仓时发一笔限价单", len(calls) == 1, str(calls))
    check(
        "镜像为 BUY 开新仓（非 reduce-only）",
        bool(calls) and calls[0]["side"] == OrderSide.BUY and calls[0]["reduce_only"] is False,
        str(calls[:1]),
    )
    check("镜像数量按资金比例 0.3", bool(calls) and abs(calls[0]["size"] - 0.3) < 1e-9, str(calls[:1]))
    mirror = main.mirrored_orders.get("7001")
    check(
        "镜像记录为多头新仓",
        bool(mirror) and mirror.get("side") == "long" and mirror.get("reduce_only") is False,
        str(mirror),
    )

    # Its own fill event must open the simulated position, not close one.
    await main.on_order_fill(fill("Close Short", oid="7001", tid="2"))
    pos = main.simulated_positions.get("xyz:SKHX")
    check(
        "镜像成交在模拟账本建多头新仓",
        bool(pos) and pos.get("side") == "long" and abs(pos.get("size", 0) - 0.3) < 1e-9,
        str(pos),
    )
    check("镜像成交不重复下市价单", not main.executor.market_calls, str(main.executor.market_calls))


async def test_mirror_close_order_with_matching_position_still_reduce_only():
    reset(positions=[target_position(side=PositionSide.SHORT)])
    main.simulated_positions["xyz:SKHX"] = {
        "size": -1.0, "entry_price": 1100.0, "side": "short", "leverage": 5,
    }
    await main._mirror_new_order({
        "coin": "xyz:SKHX",
        "side": "B",
        "sz": 30.0,
        "limitPx": 1000.0,
        "oid": "7002",
        "dir": "Close Short",
        "reduceOnly": True,
    })
    calls = main.executor.limit_calls
    check(
        "有同向仓位时镜像仍为 reduce-only",
        len(calls) == 1 and calls[0]["side"] == OrderSide.BUY and calls[0]["reduce_only"] is True,
        str(calls),
    )
    check("镜像减仓数量 0.3", bool(calls) and abs(calls[0]["size"] - 0.3) < 1e-9, str(calls[:1]))
    mirror = main.mirrored_orders.get("7002")
    check(
        "镜像记录保持空头平仓",
        bool(mirror) and mirror.get("side") == "short" and mirror.get("reduce_only") is True,
        str(mirror),
    )


async def main_():
    await test_close_short_without_position_opens_long()
    await test_close_long_without_position_opens_short()
    await test_close_short_with_short_position_still_reduce_only()
    await test_close_short_with_opposite_position_still_skipped()
    await test_mirror_close_order_without_position_opens_new()
    await test_mirror_close_order_with_matching_position_still_reduce_only()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
