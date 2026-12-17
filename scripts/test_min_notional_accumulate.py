"""Checks for Hyperliquid's $10 minimum order value on copied orders.

A small follower account can receive a per-fill share below $10. Such an
order is rejected by the exchange (`minTradeNtlRejected`), so opening fills
now accumulate same-side shares until the combined order clears the floor.
Partial reduce-only closes below $10 wait; a reduce-only order that closes the
whole position is exempt from the $10 floor and still goes out.

Run:  .venv/bin/python scripts/test_min_notional_accumulate.py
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
        return SimpleNamespace(sz_decimals=3, max_leverage=10)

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


def reset(positions=None, follower_balance=47.46):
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
    main.pending_copy_open_sizes.clear()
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


async def test_small_open_fills_accumulate_until_ten_dollars():
    reset(positions=[position(size=100.0)])
    # 100 + 300 target size = $3.20 follower share: still below $10.
    await main.on_order_fill(fill(size=100.0, tid="a1", oid="8001"))
    check("首批小额不发单", not main.executor.market_calls, str(main.executor.market_calls))
    check(
        "累计目标数量 100",
        main.pending_copy_open_sizes.get(("xyz:SMSN", "short"), {}).get("size") == 100.0,
        str(main.pending_copy_open_sizes),
    )
    check(
        "跳过原因写明低于最小下单金额",
        bool(main.last_copy_skip) and main.last_copy_skip.get("category") == "低于最小下单金额",
        str(main.last_copy_skip),
    )
    check("低估成交已去重记住", "a1" in main.processed_fill_ids, str(main.processed_fill_ids))

    await main.on_order_fill(fill(size=300.0, tid="a2", oid="8002"))
    pending = main.pending_copy_open_sizes.get(("xyz:SMSN", "short"), {})
    check("第二笔继续累计到 400", pending.get("size") == 400.0, str(pending))
    check("两笔都还没发单", not main.executor.market_calls, str(main.executor.market_calls))

    # 1300 total target size × 131.7 × (47.46 / 781000) ≈ $10.40.
    await main.on_order_fill(fill(size=900.0, tid="a3", oid="8003"))
    calls = main.executor.market_calls
    check("累计超过 $10 后只发一笔单", len(calls) == 1, str(calls))
    expected_size = 1300.0 * (47.46 / 781_000.0)
    check(
        "按累计目标数量下卖单开空",
        bool(calls) and calls[0]["side"] == OrderSide.SELL and not calls[0]["reduce_only"]
        and abs(calls[0]["size"] - expected_size) < 1e-9,
        str(calls[:1]),
    )
    check(
        "该笔金额不低于 $10",
        bool(calls) and calls[0]["size"] * 131.7 >= 10.0,
        str(calls[:1]),
    )
    check("发单后累计清空", main.pending_copy_open_sizes == {}, str(main.pending_copy_open_sizes))
    pos = main.simulated_positions.get("xyz:SMSN")
    check(
        "模拟账本建立空头仓位",
        bool(pos) and pos.get("side") == "short"
        and abs(pos.get("size", 0) + expected_size) < 1e-9,
        str(pos),
    )
    check("复制成交计数 +1", main.trades_copied_count == 1, str(main.trades_copied_count))

    # Replaying a buffered fill's tid must not inflate the buffer again.
    reset(positions=[position(size=100.0)])
    await main.on_order_fill(fill(size=100.0, tid="dup1", oid="8101"))
    await main.on_order_fill(fill(size=100.0, tid="dup1", oid="8101"))
    pending = main.pending_copy_open_sizes.get(("xyz:SMSN", "short"), {})
    check("重复成交不会重复累计", pending.get("size") == 100.0, str(pending))


async def test_pending_open_is_dropped_when_target_reduces():
    reset(positions=[position(size=100.0)])
    await main.on_order_fill(fill(size=100.0, tid="d1", oid="8201"))
    check("先有 100 的待凑单", ("xyz:SMSN", "short") in main.pending_copy_open_sizes,
          str(main.pending_copy_open_sizes))
    # Target reduces the short it was building. Follower is flat, so the close
    # fill mirrors as a new long (from the previous rule) and buffers there.
    await main.on_order_fill(fill("Close Short", size=50.0, tid="d2", oid="8202"))
    check("目标减仓后清掉同向待凑单",
          ("xyz:SMSN", "short") not in main.pending_copy_open_sizes,
          str(main.pending_copy_open_sizes))


async def test_mirror_order_below_ten_dollars_is_skipped():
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
    check("小额镜像挂单不发单", not main.executor.limit_calls, str(main.executor.limit_calls))
    check("小额镜像挂单不写入镜像表", "8301" not in main.mirrored_orders, str(main.mirrored_orders))
    check(
        "镜像跳过记录写明最低金额且带阶段",
        bool(main.last_copy_skip)
        and main.last_copy_skip.get("category") == "低于最小下单金额"
        and main.last_copy_skip.get("stage") == "镜像交易",
        str(main.last_copy_skip),
    )


async def test_full_close_below_ten_dollars_still_executes():
    reset()
    # $3.95 follower short; target closes the whole 100 short (pre-close 100).
    main.simulated_positions["xyz:SMSN"] = {
        "size": -0.03, "entry_price": 131.7, "side": "short", "leverage": 2,
    }
    await main.on_order_fill(
        fill("Close Short", size=100.0, tid="f1", oid="8401", _target_pre_close_size=100.0)
    )
    calls = main.executor.market_calls
    check(
        "整仓平仓免 $10 下限照发 reduce-only",
        len(calls) == 1 and calls[0]["side"] == OrderSide.BUY and calls[0]["reduce_only"] is True
        and abs(calls[0]["size"] - 0.03) < 1e-9,
        str(calls),
    )
    check("模拟空头已清空", "xyz:SMSN" not in main.simulated_positions,
          str(main.simulated_positions))


async def test_partial_close_below_ten_dollars_waits():
    reset(positions=[position(size=50.0)])
    main.simulated_positions["xyz:SMSN"] = {
        "size": -0.03, "entry_price": 131.7, "side": "short", "leverage": 2,
    }
    # Target still has 50 left after closing 50 of 100: half of $3.95 is $1.98.
    await main.on_order_fill(fill("Close Short", size=50.0, tid="f2", oid="8402"))
    check("低于 $10 的部分平仓不发单", not main.executor.market_calls,
          str(main.executor.market_calls))
    check(
        "部分平仓跳过原因写明最低金额",
        bool(main.last_copy_skip) and main.last_copy_skip.get("category") == "低于最小下单金额",
        str(main.last_copy_skip),
    )
    check("模拟空头仓位保留", main.simulated_positions.get("xyz:SMSN", {}).get("size") == -0.03,
          str(main.simulated_positions))


async def main_():
    await test_small_open_fills_accumulate_until_ten_dollars()
    await test_pending_open_is_dropped_when_target_reduces()
    await test_mirror_order_below_ten_dollars_is_skipped()
    await test_full_close_below_ten_dollars_still_executes()
    await test_partial_close_below_ten_dollars_waits()

    failed = [name for name, ok, _ in results if not ok]
    print(f"\n共 {len(results)} 项，通过 {len(results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_()))
