"""Checks for the per-market minimum order value.

Main-DEX perps reject orders below $10 ("MinTradeNtl"). HIP-3 builder markets
(``xyz:...`` and other prefixed symbols) accept sub-$10 orders, so their only
floor is one size tick and a small follower share is sent immediately — no
accumulation, which used to delay (or never place) xyz: copies.

Run:  .venv/bin/python scripts/test_order_minimum.py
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
    def __init__(self, decimals=None):
        self.decimals = {"xyz:SMSN": 3, "xyz:SKHX": 3, "BTC": 3}
        self.decimals.update(decimals or {})
        self.market_calls = []
        self.limit_calls = []
        self.last_error = None

    async def get_asset(self, symbol):
        value = self.decimals.get(symbol)
        return None if value is None else SimpleNamespace(sz_decimals=value, max_leverage=10)

    async def get_max_leverage(self, symbol):
        return 10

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
    def __init__(self, target_balance=781_000.0):
        self.target_balance = target_balance

    async def get_portfolio_account_value(self, address):
        return self.target_balance


FOLLOWER_BALANCE = 47.46
TARGET_BALANCE = 781_000.0
RATIO = FOLLOWER_BALANCE / TARGET_BALANCE


def position(symbol="xyz:SMSN", side=PositionSide.SHORT, size=100.0, leverage=5.0):
    return Position(
        symbol=symbol,
        side=side,
        size=size,
        entry_price=131.7,
        current_price=131.7,
        leverage=leverage,
        unrealized_pnl=0.0,
    )


def fill(direction="Open Short", size=100.0, tid="1", oid="8001", symbol="xyz:SMSN", **extra):
    data = {
        "coin": symbol,
        "dir": direction,
        "sz": size,
        "px": 131.7,
        "oid": oid,
        "tid": tid,
    }
    data.update(extra)
    return data


def reset(positions=None, follower_balance=FOLLOWER_BALANCE):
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


async def test_min_order_notional_per_venue():
    main.executor = StubExecutor({"xyz:SKHX": 3, "BTC": 5})
    # HIP-3: one tick only (0.001 × 828.36 = $0.83), even though it is < $10.
    value = await main.min_order_notional("xyz:SKHX", 828.36)
    check("HIP-3 最小下单额是一手", abs(value - 0.82836) < 1e-9, str(value))
    # Main DEX: $10 floor (one tick is $0.50 at 50k with 5 decimals).
    value = await main.min_order_notional("BTC", 50_000.0)
    check("主 DEX 最小下单额是 $10", abs(value - 10.0) < 1e-9, str(value))
    # Main DEX where one tick already exceeds $10 keeps the tick.
    value = await main.min_order_notional("BTC", 2_000_000.0)
    check("主 DEX 一手超过 $10 时取一手", abs(value - 20.0) < 1e-9, str(value))
    # Closing the whole position is exempt on every venue.
    value = await main.min_order_notional("BTC", 50_000.0, closing_whole_position=True)
    check("整仓平仓主 DEX 只按一手", abs(value - 0.5) < 1e-9, str(value))
    main.executor = StubExecutor()
    value = await main.min_order_notional("xyz:UNKNOWN", 100.0)
    check("取不到 tick 时不设门槛", value is None, str(value))


async def test_hip3_small_open_fill_is_sent_immediately():
    reset(positions=[position(size=100.0)])
    await main.on_order_fill(fill(size=100.0, tid="a1", oid="8001"))
    calls = main.executor.market_calls
    expected = 100.0 * RATIO
    check("xyz 小额开仓立即发单", len(calls) == 1, str(calls))
    check(
        "按比例下卖单开空",
        bool(calls) and calls[0]["symbol"] == "xyz:SMSN"
        and calls[0]["side"] == OrderSide.SELL
        and calls[0]["reduce_only"] is False
        and abs(calls[0]["size"] - expected) < 1e-9,
        str(calls[:1]),
    )
    check(
        "金额低于 $10 仍发单（仅受一手约束）",
        bool(calls) and calls[0]["size"] * 131.7 < 10.0,
        str(calls[:1]),
    )
    pos = main.simulated_positions.get("xyz:SMSN")
    check(
        "模拟账本建立空头仓位",
        bool(pos) and pos.get("side") == "short" and abs(pos.get("size", 0) + expected) < 1e-9,
        str(pos),
    )
    check("复制成交计数 +1", main.trades_copied_count == 1, str(main.trades_copied_count))
    check("不再有待凑单缓存", not hasattr(main, "pending_copy_open_sizes"))

    # A second fill is its own order right away; shares are never merged.
    await main.on_order_fill(fill(size=300.0, tid="a2", oid="8002"))
    calls = main.executor.market_calls
    check("第二笔小额成交单独立刻发单", len(calls) == 2, str(calls))
    check(
        "第二笔按自身数量下单",
        len(calls) == 2 and abs(calls[1]["size"] - 300.0 * RATIO) < 1e-9,
        str(calls),
    )


async def test_main_dex_small_open_fill_is_skipped():
    reset(positions=[position(symbol="BTC", size=100.0)])
    await main.on_order_fill(fill(symbol="BTC", size=100.0, tid="b1", oid="8101"))
    check("主 DEX 低于 $10 的开仓不发单", not main.executor.market_calls,
          str(main.executor.market_calls))
    check(
        "跳过原因写明低于最小下单金额",
        bool(main.last_copy_skip) and main.last_copy_skip.get("category") == "低于最小下单金额",
        str(main.last_copy_skip),
    )
    check("未建立模拟仓位", "BTC" not in main.simulated_positions,
          str(main.simulated_positions))


async def test_hip3_order_below_one_lot_is_skipped():
    # Tiny follower: 100 × (0.5 / 781000) = 0.000064 < one lot (0.001).
    reset(positions=[position(size=100.0)], follower_balance=0.5)
    await main.on_order_fill(fill(size=100.0, tid="c1", oid="8201"))
    check("xyz 不足一手仍跳过", not main.executor.market_calls,
          str(main.executor.market_calls))
    check(
        "跳过原因写明低于最小下单金额",
        bool(main.last_copy_skip) and main.last_copy_skip.get("category") == "低于最小下单金额",
        str(main.last_copy_skip),
    )


async def test_hip3_mirror_order_below_ten_dollars_is_sent():
    reset(positions=[position(size=100.0)])
    await main._mirror_new_order({
        "coin": "xyz:SMSN",
        "side": "A",
        "sz": 100.0,
        "limitPx": 131.7,
        "oid": "8301",
        "dir": "Open Short",
        "reduceOnly": False,
    })
    calls = main.executor.limit_calls
    check("xyz 小额镜像挂单立即发单", len(calls) == 1, str(calls))
    check(
        "镜像挂单方向数量正确且低于 $10",
        bool(calls) and calls[0]["side"] == OrderSide.SELL
        and abs(calls[0]["size"] - 100.0 * RATIO) < 1e-9
        and calls[0]["size"] * calls[0]["price"] < 10.0,
        str(calls[:1]),
    )
    check("镜像挂单写入映射表", "8301" in main.mirrored_orders, str(main.mirrored_orders))


async def test_main_dex_mirror_order_below_ten_dollars_is_skipped():
    reset(positions=[position(symbol="BTC", size=100.0)])
    await main._mirror_new_order({
        "coin": "BTC",
        "side": "A",
        "sz": 100.0,
        "limitPx": 131.7,
        "oid": "8302",
        "dir": "Open Short",
        "reduceOnly": False,
    })
    check("主 DEX 小额镜像挂单不发单", not main.executor.limit_calls,
          str(main.executor.limit_calls))
    check("主 DEX 小额镜像挂单不写入镜像表", "8302" not in main.mirrored_orders,
          str(main.mirrored_orders))
    check(
        "镜像跳过记录写明最低金额且带阶段",
        bool(main.last_copy_skip)
        and main.last_copy_skip.get("category") == "低于最小下单金额"
        and main.last_copy_skip.get("stage") == "镜像交易",
        str(main.last_copy_skip),
    )


async def test_hip3_partial_close_below_ten_dollars_is_sent():
    reset(positions=[position(size=50.0)])
    main.simulated_positions["xyz:SMSN"] = {
        "size": -0.03, "entry_price": 131.7, "side": "short", "leverage": 2,
    }
    # Target closes 50 of 100: follower closes half of 0.03 = 0.015 ≈ $1.98.
    await main.on_order_fill(fill("Close Short", size=50.0, tid="d1", oid="8401"))
    calls = main.executor.market_calls
    check("xyz 低于 $10 的部分减仓照发 reduce-only", len(calls) == 1, str(calls))
    check(
        "减仓方向与数量按比例",
        bool(calls) and calls[0]["side"] == OrderSide.BUY and calls[0]["reduce_only"] is True
        and abs(calls[0]["size"] - 0.015) < 1e-9,
        str(calls[:1]),
    )
    pos = main.simulated_positions.get("xyz:SMSN")
    check("模拟空头剩余 0.015", bool(pos) and abs(pos.get("size", 0) + 0.015) < 1e-9,
          str(pos))


async def test_main_dex_partial_close_below_ten_dollars_waits():
    reset(positions=[position(symbol="BTC", size=50.0)])
    main.simulated_positions["BTC"] = {
        "size": -0.03, "entry_price": 131.7, "side": "short", "leverage": 2,
    }
    await main.on_order_fill(fill("Close Short", symbol="BTC", size=50.0, tid="e1", oid="8501"))
    check("主 DEX 低于 $10 的部分平仓不发单", not main.executor.market_calls,
          str(main.executor.market_calls))
    check(
        "部分平仓跳过原因写明最低金额",
        bool(main.last_copy_skip) and main.last_copy_skip.get("category") == "低于最小下单金额",
        str(main.last_copy_skip),
    )
    check("模拟空头仓位保留", main.simulated_positions.get("BTC", {}).get("size") == -0.03,
          str(main.simulated_positions))


async def test_main_dex_full_close_below_ten_dollars_still_executes():
    reset()
    main.simulated_positions["BTC"] = {
        "size": -0.03, "entry_price": 131.7, "side": "short", "leverage": 2,
    }
    await main.on_order_fill(
        fill("Close Short", symbol="BTC", size=100.0, tid="f1", oid="8601",
             _target_pre_close_size=100.0)
    )
    calls = main.executor.market_calls
    check(
        "主 DEX 整仓平仓免 $10 下限照发 reduce-only",
        len(calls) == 1 and calls[0]["side"] == OrderSide.BUY
        and calls[0]["reduce_only"] is True and abs(calls[0]["size"] - 0.03) < 1e-9,
        str(calls),
    )
    check("模拟空头已清空", "BTC" not in main.simulated_positions,
          str(main.simulated_positions))


async def main_():
    await test_min_order_notional_per_venue()
    await test_hip3_small_open_fill_is_sent_immediately()
    await test_main_dex_small_open_fill_is_skipped()
    await test_hip3_order_below_one_lot_is_skipped()
    await test_hip3_mirror_order_below_ten_dollars_is_sent()
    await test_main_dex_mirror_order_below_ten_dollars_is_skipped()
    await test_hip3_partial_close_below_ten_dollars_is_sent()
    await test_main_dex_partial_close_below_ten_dollars_waits()
    await test_main_dex_full_close_below_ten_dollars_still_executes()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
